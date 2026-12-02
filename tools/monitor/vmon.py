#!/usr/bin/env python3
"""VIctory session monitor. Usually reached through run.sh:

  ./run.sh play                       play, monitored (MONITOR=1, the default)
  ./run.sh play MONITOR=deep          play with deep diagnostics
  ./run.sh play MONITOR=0             play without the monitor
  ./run.sh report [id|-N|last]        analyse a session (again) and print its report
  ./run.sh sessions                   list sessions
  ./run.sh compare A B [C...]         compare sessions
  ./run.sh recover                    finish sessions a freeze or power-off cut short
  ./run.sh clean [--keep N] [--yes]   disk use; delete old sessions
  ./run.sh doctor                     what this machine can measure, and advice
  ./run.sh import LOG...              make sessions of older local/run/*.log files

Session folders: local/sessions/<id>/ (see tools/monitor/README.md).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def cmd_report(a):
    import analyze
    d = C.resolve(a.session)
    if (d / C.RUNNING).exists():
        import recover
        r = recover.recover(d, quiet=True)
        if r is None:
            print(f"{d.name} is still running; analysing what it has so far")
    s = analyze.analyze(d, quiet=True)
    if a.json:
        print(json.dumps(s, indent=1, default=str))
    elif a.full:
        print((d / C.REPORT).read_text())
    else:
        print(f"{d.name}: {s['outcome']['text']}")
        for h in s["headline"]:
            print("  " + h)
        for r in s["recommendations"][:6]:
            print(f"  - [{r['kind']}, {r['confidence']}] {r['text'][:220]}")
        print(f"report: {d / C.REPORT}")


def cmd_sessions(a):
    rows = []
    for d in C.sessions():
        s = C.read_json(d / C.SUMMARY) or {}
        m = C.read_json(d / C.META) or {}
        perf = s.get("performance", {})
        fps = (perf.get("gameplay") or {}).get("avg_fps") or (perf.get("windows") or {}).get("fps_median_gameplay")
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        state = "RUNNING" if (d / C.RUNNING).exists() else (s.get("outcome", {}).get("class") or "not analysed")
        if (d / C.RECOVERED).exists():
            state += " (recovered)"
        rows.append((d.name, C.fmt_s(s.get("duration_s")), str(fps or "-"), state,
                     f"{size / 1048576:.1f}M", "import" if m.get("imported") else m.get("monitor", {}).get("level", "")))
    if not rows:
        print("no sessions yet")
        return
    w = [max(len(r[i]) for r in rows) for i in range(6)]
    print("  ".join(h.ljust(w[i]) for i, h in enumerate(["session", "length", "fps", "outcome", "size", "level"])))
    for r in rows:
        print("  ".join(x.ljust(w[i]) for i, x in enumerate(r)))


def cmd_compare(a):
    import compare
    if len(a.sessions) < 2:
        sys.exit("compare needs two sessions or more (ids, prefixes, -1 -2 for the newest)")
    text = compare.compare(a.sessions)
    if a.out:
        Path(a.out).write_text(text)


def cmd_recover(a):
    import recover
    done = recover.recover_all(quiet=False)
    if not done:
        print("no unfinished sessions")


def cmd_clean(a):
    all_ = C.sessions()
    total = sum(f.stat().st_size for d in all_ for f in d.rglob("*") if f.is_file())
    print(f"{len(all_)} sessions, {total / 1048576:.1f} MiB in {C.SESSIONS}")
    keep = set(all_[-a.keep:]) if a.keep else set(all_)
    old = [d for d in all_ if d not in keep and not (d / "KEEP").exists() and not (d / C.RUNNING).exists()]
    if a.compress:
        z = shutil.which("zstd")
        if not z:
            sys.exit("zstd is not installed")
        for d in all_[:-5]:
            for name in (C.GAME_LOG, C.TELEMETRY):
                f = d / name
                if f.exists() and f.stat().st_size > 1 << 20:
                    subprocess.run([z, "-q", "-19", "--rm", str(f)], check=False)
                    print(f"compressed {f}")
    if not old:
        print("nothing to delete" + ("" if a.keep else " (pass --keep N to keep the newest N; a KEEP file protects a session)"))
        return
    size = sum(f.stat().st_size for d in old for f in d.rglob("*") if f.is_file())
    print(f"{'deleting' if a.yes else 'would delete'} {len(old)} sessions ({size / 1048576:.1f} MiB):")
    for d in old:
        print(f"  {d.name}")
        if a.yes:
            shutil.rmtree(d)
    if not a.yes:
        print("run again with --yes to delete")


def cmd_doctor(a):
    import probe
    gpu = probe.dgpu(os.environ.get("DRI_PRIME"))
    print("GPU:", json.dumps(gpu, indent=1))
    print("\nWhat can be measured here:")
    for k, v in probe.capabilities(gpu).items():
        print(f"  {k:36s} {v}")
    print("\nSystem:")
    jd = probe.journald()
    print(f"  journal: persistent={jd['persistent']} storage={jd['storage']} sync={jd['sync_interval']}")
    eo = probe.earlyoom()
    print(f"  earlyoom: {eo['active']} {eo['cmdline'] or ''}")
    sw = probe.swaps()
    print(f"  swap: {', '.join(f'{x['name']} {x['size_mib']} MiB' for x in sw['devices'])}; zram: {sw['zram'] or 'none'}")
    sc = probe.sysctls()
    print("  " + ", ".join(f"{k}={v}" for k, v in sc.items()))
    print("\nAdvice (nothing is changed for you):")
    advice = []
    if "default" in jd["sync_interval"]:
        advice.append("journald writes ordinary messages to disk every 5 min: a hard freeze can lose the kernel's last words. "
                      "printf '[Journal]\\nSyncIntervalSec=15s\\n' | sudo tee /etc/systemd/journald.conf.d/sync.conf")
    if not jd["persistent"]:
        advice.append("the journal is not persistent: sudo mkdir -p /var/log/journal && sudo systemctl restart systemd-journald")
    s = sc.get("kernel.sysrq", "")
    if s.isdigit() and int(s) != 1 and not int(s) & 64:
        advice.append(f"kernel.sysrq={s}: Alt+SysRq+F (OOM kill on demand) is off; 246 allows it: "
                      "echo 'kernel.sysrq = 246' | sudo tee /etc/sysctl.d/90-sysrq.conf")
    if eo["cmdline"] and "-s 100" in eo["cmdline"]:
        advice.append("earlyoom runs with -s 100,100: it acts on RAM alone, ignoring swap. With 16 GiB of swap the system can "
                      "thrash on swap for a long time while RAM looks available; the monitor's memory guard watches "
                      "memory PSI for that case.")
    caps = probe.capabilities(gpu)
    if caps.get("ttm_page_pool") != "ok":
        advice.append("debugfs is root-only: TTM pool and amdgpu_pm_info are not read (not needed for the defaults).")
    for x in advice:
        print("  - " + x)


def cmd_import(a):
    """Old logs as sessions: analysed like new ones, and if their boot ended
    without a shutdown, the journal of that boot is read for them."""
    import re
    import analyze
    import recover
    for log in a.logs:
        src = Path(log).resolve()
        if not src.is_file():
            print(f"skip {log}: not a file")
            continue
        parsed = analyze.parse_log(src)
        t0 = (parsed or {}).get("first_t") or src.stat().st_mtime
        t1 = (parsed or {}).get("last_t") or src.stat().st_mtime
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(t0)) + "-import-" + src.stem[:40]
        d = C.SESSIONS / name
        if d.exists():
            print(f"skip {log}: already imported as {name}")
            continue
        d.mkdir(parents=True)
        shutil.copy2(src, d / C.GAME_LOG)
        b = recover.boot_of(t1) or recover.boot_of(t0)
        cfg = _config_from_log(src)
        for k in ("swapchain", "fullscreen", "card_mb_for_title"):
            if (parsed or {}).get("facts", {}).get(k):
                cfg[k] = str(parsed["facts"][k])
        meta = {"id": name, "mode": "play", "imported": str(src), "created": t0, "created_iso": C.now_iso(t0),
                "boot_id": b["boot_id"] if b else "", "monitor": {"level": "import (log only)"}, "config": cfg,
                "env": cfg, "launch": {}, "git": {}, "knobs": {}}
        C.write_json(d / C.META, meta)
        if b and b["boot_id"] != C.boot_id():
            (d / C.RUNNING).write_text(b["boot_id"])
            r = recover.recover(d, quiet=True)
            v = (r or {}).get("verdict", "")
            cmd = ((r or {}).get("scope") or {}).get("command") or ""
            m = re.search(r"--console (\S+?)\.?$", cmd)
            if m or ".exe" in cmd:
                if m:
                    meta["config"]["CONSOLE"] = m[1]
                exe = re.search(r"play-wine\.sh (\S+\.exe)", cmd)
                if exe:
                    meta["launch"] = {"exe": {"path": exe[1]}}
                meta["unit"] = r["scope"]["unit"]
                C.write_json(d / C.META, meta)
                analyze.analyze(d, quiet=True)
        else:
            v = "same boot as now"
            analyze.analyze(d, quiet=True)
        s = C.read_json(d / C.SUMMARY) or {}
        print(f"{name}: {s.get('outcome', {}).get('text', '?')} [{v}]")


def _config_from_log(path):
    """The little a pre-monitor log says of its configuration."""
    import re
    cfg = {}
    try:
        text = path.read_text(errors="replace")[:400000]
    except OSError:
        return cfg
    text = C.strip_ansi(text)
    m = re.search(r"Selected (Series [SX])", text) or re.search(r"device\.model`, value: `Xbox (Series [SX])", text)
    if m:
        cfg["CONSOLE"] = m[1].lower().replace(" ", "-")
    m = re.search(r"presenting to a window width=(\d+) height=(\d+)", text)
    if m:
        cfg["swapchain"] = f"{m[1]}x{m[2]}"
    m = re.search(r"card_mb_for_title=(\d+)", text)
    if m:
        cfg["card_mb_for_title"] = m[1]
    return cfg


def cmd_bench(a):
    """The sampler alone for a while, no game: its cost on this machine."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="vmon-bench-", dir=os.environ.get("TMPDIR")))
    C.write_json(tmp / C.META, {"id": "bench", "created": time.time(), "monitor": {"level": a.level}, "unit": "none"})
    (tmp / C.RUNNING).write_text("")
    p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("sampler.py")), str(tmp), "--unit=vmon-bench-none",
                          f"--level={a.level}"])
    time.sleep(a.seconds)
    p.terminate()
    p.wait(timeout=30)
    ev = C.read_jsonl(tmp / C.EVENTS)
    end = next((e for e in reversed(ev) if e.get("ev") == "sampler_end"), {})
    ov = end.get("overhead", {})
    tel = C.read_jsonl(tmp / C.TELEMETRY)
    print(json.dumps(ov, indent=1))
    print(f"telemetry: {len(tel)} samples, {(tmp / C.TELEMETRY).stat().st_size / max(1, len(tel)):.0f} bytes each")
    print(f"folder: {tmp}")


def main():
    ap = argparse.ArgumentParser(prog="vmon", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("begin")
    b.add_argument("--mode", required=True)
    b.add_argument("--unit", required=True)
    b.add_argument("--exe", required=True)
    b.add_argument("--cap", type=int)
    b.add_argument("--level", default="normal")
    b.add_argument("rest", nargs="*")
    e = sub.add_parser("end")
    e.add_argument("session")
    e.add_argument("--rc", type=int, default=0)
    e.add_argument("--wait", type=float, default=60)
    s = sub.add_parser("sample")
    s.add_argument("argv", nargs=argparse.REMAINDER)
    r = sub.add_parser("report")
    r.add_argument("session", nargs="?")
    r.add_argument("--full", action="store_true")
    r.add_argument("--json", action="store_true")
    sub.add_parser("sessions")
    c = sub.add_parser("compare")
    c.add_argument("sessions", nargs="+")
    c.add_argument("--out")
    sub.add_parser("recover")
    cl = sub.add_parser("clean")
    cl.add_argument("--keep", type=int, default=0)
    cl.add_argument("--compress", action="store_true")
    cl.add_argument("--yes", action="store_true")
    sub.add_parser("doctor")
    im = sub.add_parser("import")
    im.add_argument("logs", nargs="+")
    be = sub.add_parser("bench")
    be.add_argument("seconds", type=float, nargs="?", default=60)
    be.add_argument("--level", default="normal")
    st = sub.add_parser("selftest")
    st.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    if a.cmd == "begin":
        import session
        session.begin(a)
    elif a.cmd == "end":
        import session
        session.end(a)
    elif a.cmd == "sample":
        import sampler
        sampler.main(a.argv)
    elif a.cmd == "selftest":
        import selftest
        selftest.run(keep=a.keep)
    else:
        globals()["cmd_" + a.cmd](a)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        pass
