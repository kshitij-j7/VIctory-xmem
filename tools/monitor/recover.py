"""Sessions that never finished: after a freeze and a power-off, or when the
sampler itself was killed.

A session folder still holding `RUNNING` was not finalized. If it was started
in an earlier boot, that boot's journal is read for the session's window: the
kernel's and EarlyOOM's messages, and whether the boot ended with a shutdown
or simply stopped (the signature of a hard freeze or power loss). The result
goes to `recovered.json` and `recovered-kernel.jsonl`, the session is marked
recovered, and its report is written.
"""

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

CLEAN_END = ("systemd-shutdown", "Journal stopped", "Reached target shutdown.target", "Shutting down.",
             "reboot: Restarting system", "reboot: Power down", "System is powering down",
             "PM: suspend entry", "PM: hibernation entry")


def journal(args, limit_lines=20000):
    try:
        r = subprocess.run(["journalctl", "--no-pager", "-o", "json", *args], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = []
    for raw in r.stdout.splitlines()[-limit_lines:]:
        try:
            j = json.loads(raw)
        except ValueError:
            continue
        msg = j.get("MESSAGE")
        if isinstance(msg, list):
            msg = bytes(msg).decode(errors="replace")
        if not isinstance(msg, str):
            continue
        out.append({
            "t": int(j.get("__REALTIME_TIMESTAMP", 0)) / 1e6,
            "src": "earlyoom" if j.get("SYSLOG_IDENTIFIER") == "earlyoom" else (
                "kernel" if j.get("_TRANSPORT") == "kernel" else j.get("SYSLOG_IDENTIFIER") or j.get("_COMM") or "?"),
            "pri": int(j.get("PRIORITY", 6)),
            "msg": msg,
        })
    return out


def boots():
    try:
        r = subprocess.run(["journalctl", "--list-boots", "-o", "json", "--no-pager"], capture_output=True,
                           text=True, timeout=20)
        data = json.loads(r.stdout or "[]")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    return [{"boot_id": b.get("boot_id", "").replace("-", ""), "index": b.get("index"),
             "first": b.get("first_entry", 0) / 1e6, "last": b.get("last_entry", 0) / 1e6} for b in data]


def boot_of(t):
    """The boot that was running at Unix time t."""
    for b in boots():
        if b["first"] <= t <= b["last"] + 1:
            return b
    return None


def scope_story(boot, unit, t_hint):
    """What systemd and the kernel said of the game's scope in that boot:
    its start (and command line), its end, and any OOM kill inside it. With
    no unit known (imported logs), the scope started closest to t_hint."""
    if not unit:
        starts = [r for r in journal(["-b", boot, "--user-unit=um-*"]) or [] if r["msg"].startswith("Started um-")]
        near = [r for r in starts if t_hint - 30 <= r["t"] <= t_hint + 120]
        if not near:
            return None
        r = min(near, key=lambda r: abs(r["t"] - t_hint))
        unit = r["msg"].split()[1]
        if unit.endswith(".scope"):
            unit = unit[: -len(".scope")]
    lines = journal(["-b", boot, f"--user-unit={unit}.scope"]) or []
    story = {"unit": unit, "started_t": None, "ended_t": None, "command": None, "end_msg": None, "oom": []}
    for r in lines:
        m = r["msg"]
        if m.startswith("Started ") and story["started_t"] is None:
            story["started_t"] = r["t"]
            story["command"] = m.split(" - ", 1)[1][:600] if " - " in m else None
        elif any(k in m for k in ("Consumed", "Stopped", "Deactivated", "Failed with result")):
            story["ended_t"] = r["t"]
            story["end_msg"] = m[:300]
        if "OOM" in m or "oom" in m:
            story["oom"].append(f"{time.strftime('%H:%M:%S', time.localtime(r['t']))} {m[:200]}")
    # The kernel names the victim's cgroup in its oom-kill line; the line
    # after says which task died.
    k = journal(["-b", boot, "_TRANSPORT=kernel", "--grep", f"{unit}|Killed process"]) or []
    hit = [r for r in k if unit in r["msg"]]
    for r in hit:
        story["oom"].append(f"{time.strftime('%H:%M:%S', time.localtime(r['t']))} kernel: {r['msg'][:240]}")
        for x in k:
            if "Killed process" in x["msg"] and 0 <= x["t"] - r["t"] < 3:
                story["oom"].append(f"{time.strftime('%H:%M:%S', time.localtime(x['t']))} kernel: {x['msg'][:240]}")
                story["ended_t"] = story["ended_t"] or x["t"]
    return story


def last_sample(d):
    """The last telemetry record that reached the disk."""
    last = None
    try:
        with open(d / C.TELEMETRY, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            for raw in f.read().splitlines():
                raw = raw.strip(b"\x00 ")
                if raw.startswith(b"{"):
                    try:
                        last = json.loads(raw)
                    except ValueError:
                        pass
    except OSError:
        pass
    return last


def recover(d, quiet=False):
    meta = C.read_json(d / C.META, {})
    boot = meta.get("boot_id") or ""
    current = C.boot_id()
    last = last_sample(d)
    t_start = meta.get("created", 0)
    t_last = (last or {}).get("t") or t_start
    rec = {"recovered_at": time.time(), "session_boot": boot, "current_boot": current,
           "last_sample_t": t_last, "last_sample": last}
    if boot and boot != current:
        b = next((x for x in boots() if x["boot_id"] == boot), None)
        rec["boot"] = b
        if b:
            # The session's window in its boot, plus the boot's very end.
            since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_start - 60))
            k = journal(["-b", boot, "--since", since, "_TRANSPORT=kernel", "+", "SYSLOG_IDENTIFIER=earlyoom"]) or []
            tail = journal(["-b", boot, "-n", "60"]) or []
            with open(d / "recovered-kernel.jsonl", "w") as f:
                for r in k:
                    f.write(json.dumps(r) + "\n")
            clean = any(any(s in r["msg"] for s in CLEAN_END) for r in tail[-40:])
            story = scope_story(boot, meta.get("unit"), t_start)
            rec["scope"] = story
            # The boot's end concerns this session only if the game was
            # still there (its scope never ended) or ended right before.
            end_of_game = (story or {}).get("ended_t")
            related = not clean and (end_of_game is None or b["last"] - end_of_game < 180)
            rec["boot_end"] = {
                "related_to_session": related,
                "last_entry_t": b["last"],
                "clean_shutdown": clean,
                "seconds_after_last_sample": round(b["last"] - t_last, 1) if t_last else None,
                "tail": [f"{time.strftime('%H:%M:%S', time.localtime(r['t']))} {r['src']}: {r['msg'][:200]}" for r in tail[-25:]],
            }
            if clean:
                rec["verdict"] = "the boot ended cleanly after the session stopped recording"
            elif related:
                rec["verdict"] = ("the boot ended without a shutdown while the game was still running (or right after it "
                                  "ended): hard freeze, power loss or forced power-off")
            else:
                gone = time.strftime("%H:%M:%S", time.localtime(end_of_game))
                rec["verdict"] = (f"the game's scope ended at {gone}; the boot froze or lost power later "
                                  f"({round((b['last'] - end_of_game) / 60)} min after), which this session does not explain")
            rec["kernel_lines"] = len(k)
        else:
            rec["verdict"] = "the session's boot is no longer in the journal (rotated, or the journal is not persistent)"
    elif boot == current:
        unit = meta.get("sampler_unit")
        alive = False
        if unit:
            r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
            alive = r.stdout.strip() in ("active", "activating", "deactivating")
        if alive:
            return None  # still running
        rec["verdict"] = "the sampler ended without finishing (killed, or it crashed) in this boot"
    C.write_json(d / C.RECOVERED, rec)
    try:
        (d / C.RUNNING).unlink()
    except OSError:
        pass
    try:
        import analyze
        analyze.analyze(d, quiet=True)
    except Exception as e:
        with open(d / "analysis_error.txt", "w") as f:
            f.write(repr(e))
    if not quiet:
        print(f"recovered {d.name}: {rec.get('verdict')}")
    return rec


def recover_all(quiet=False):
    done = []
    for d in C.sessions():
        if (d / C.RUNNING).exists():
            r = recover(d, quiet=quiet)
            if r:
                done.append((d, r))
    return done
