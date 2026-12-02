"""Turns a session folder into `summary.json` (for tools and comparisons) and
`report.md` (for people and coding agents).

Rules this follows:
* Every number says where it comes from. "Measured" are values read from a
  counter or a timestamp; "inferred" are conclusions drawn from several, and
  carry a confidence and the evidence they rest on.
* Co-occurrence is reported as co-occurrence: a signal that is present in
  stutter seconds more often than in ordinary ones is a lead, not a cause.
* When there is too little data for a conclusion, the report says so instead
  of drawing one.
"""

import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
import frametrace  # noqa: E402
import probe  # noqa: E402

GAMEPLAY_DRAWS = 150  # draws per frame above which a scene is counted as gameplay, not a menu or loading screen
STUTTER_MS = 40.0

TRACING = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z\s+(TRACE|DEBUG|INFO|WARN|ERROR)\s+(\S+?):\s(.*)$")
KV = re.compile(r'(\w+)=("[^"]*"|\[[^\]]*\]|\S+)')
RESIDENCY = re.compile(
    r"page residency: (\d+) MB of (\d+) MB of paged title memory on the card, card room for the title (\d+) MB, "
    r"(\d+) MB of the card free; since the start (\d+) pages moved up \((\d+) of them.*?\), (\d+) down cold, "
    r"(\d+) down for room, (\d+) down when the processor touched them, (\d+) taken from the processor to watch, "
    r"(\d+) touched while watched or up, (\d+) not moved by the driver, ([\d.]+) s moving; (\d+) pages wait for room")
UNIFIED = re.compile(r"unified memory: (\d+) MB in RAM, (\d+) MB in VRAM in (\d+) pools")
EXC = re.compile(r"VIctory: (first-chance|unhandled) exception (0x[0-9a-fA-F]+) at (\S+)(?: \((.*)\))?")


def ts(s):
    return datetime.fromisoformat(s + "+00:00").timestamp()


def num(v):
    try:
        return float(v.strip('"'))
    except (ValueError, AttributeError):
        return v


# --- the game's log -----------------------------------------------------------


def parse_log(path):
    out = {
        "lines": 0, "first_t": None, "last_t": None, "build": None, "stats": defaultdict(list),
        "pacing": [], "residency": [], "unified": [], "errors": [], "warn_kinds": Counter(),
        "exceptions": [], "device_removed": [], "vkd3d_err": 0, "vkd3d_err_examples": [], "title_tail": [],
        "compiles": [], "markers": {}, "budget_changes": [], "facts": {}, "panics": [], "crash_exit": None,
    }
    try:
        f = open(path, "rb")
    except OSError:
        return None
    last_t = None
    pending_exc = None
    with f:
        for raw in f:
            out["lines"] += 1
            line = C.ANSI.sub(b"", raw).decode(errors="replace").rstrip("\n")
            m = TRACING.match(line)
            if pending_exc is not None:
                if line.startswith("  ") and len(pending_exc["detail"]) < 12:
                    pending_exc["detail"].append(line.strip())
                    continue
                pending_exc = None
            if not m:
                # Lines of ours without a timestamp, and the layers' own.
                if line.startswith("build "):
                    mm = re.match(r"build\s+(\S+)\s+\(([0-9a-f]+)\)", line)
                    if mm:
                        out["build"] = {"version": mm[1], "id": mm[2]}
                elif "VIctory:" in line:
                    e = EXC.search(line)
                    if e:
                        pending_exc = {"t": last_t, "kind": e[1], "code": e[2].lower(), "at": e[3],
                                       "what": e[4], "detail": []}
                        out["exceptions"].append(pending_exc)
                    elif "host GPU failure" in line or "device removed" in line:
                        out["device_removed"].append({"t": last_t, "line": line[:300]})
                    elif "crash exit" in line:
                        out["crash_exit"] = {"t": last_t, "line": line[:300]}
                elif ":err:" in line:
                    out["vkd3d_err"] += 1
                    if len(out["vkd3d_err_examples"]) < 8:
                        out["vkd3d_err_examples"].append(line[:240])
                elif re.match(r"\d+ pipelines known", line):
                    out["facts"]["pipelines_known"] = line[:300]
                    out["markers"].setdefault("pipelines_checked", last_t)
                elif re.match(r"\d+ made in \d+ s", line):
                    out["facts"]["pipelines_made"] = line[:300]
                elif "native pipelines on disk" in line:
                    out["markers"].setdefault("pipelines_ready", last_t)
                    out["facts"]["native_pipelines"] = line[:300]
                elif line.startswith("frame rate:"):
                    out["facts"]["frame_rate"] = line[:300]
                elif "panicked at" in line:
                    out["panics"].append({"t": last_t, "line": line[:300]})
                continue
            t = ts(m[1])
            last_t = t
            if out["first_t"] is None:
                out["first_t"] = t
            out["last_t"] = t
            level, target, msg = m[2], m[3], m[4]
            if target == "stats":
                kind, _, rest = msg.partition(" ")
                out["stats"][kind].append((t, {k: num(v) for k, v in KV.findall(rest)}))
                continue
            if level == "ERROR":
                if len(out["errors"]) < 300:
                    out["errors"].append({"t": t, "target": target, "msg": msg[:300]})
            elif level == "WARN":
                out["warn_kinds"][f"{target}: {re.sub(r'[0-9]+', '#', msg[:70])}"] += 1
            if target == "victory_gpu::frame::pace":
                d = {k: num(v) for k, v in KV.findall(msg)}
                bands = d.get("bands")
                if isinstance(bands, str):
                    d["bands"] = [int(x) for x in re.findall(r"\d+", bands)]
                out["pacing"].append((t, d))
            elif msg.startswith("page residency:"):
                r = RESIDENCY.search(msg)
                if r:
                    v = [float(x) for x in r.groups()]
                    out["residency"].append((t, {
                        "card_mb": v[0], "paged_mb": v[1], "room_mb": v[2], "card_free_mb": v[3], "up": v[4],
                        "up_seen": v[5], "down_cold": v[6], "down_room": v[7], "down_touched": v[8],
                        "watched": v[9], "struck": v[10], "not_placed": v[11], "moving_s": v[12], "held_back": v[13]}))
            elif msg.startswith("unified memory:") and " MB in RAM" in msg:
                u = UNIFIED.search(msg)
                if u:
                    out["unified"].append((t, {"ram_mb": int(u[1]), "vram_mb": int(u[2]), "pools": int(u[3])}))
            elif "shader translated" in msg or msg.startswith("host pipeline shaders"):
                out["compiles"].append(t)
            elif target == "title":
                out["title_tail"] = (out["title_tail"] + [msg[:240]])[-25:]
            elif "card_mb_for_title=" in msg:
                mm = re.search(r"card_mb_for_title=(\d+)", msg)
                out["facts"]["card_mb_for_title"] = int(mm[1])
            elif msg.startswith("presenting to a window"):
                mm = re.search(r"width=(\d+) height=(\d+)", msg)
                out["facts"]["swapchain"] = f"{mm[1]}x{mm[2]}" if mm else msg
                out["markers"].setdefault("swapchain", t)
            elif "made borderless full screen" in msg:
                mm = re.search(r"width=(\d+) height=(\d+)", msg)
                out["facts"]["fullscreen"] = f"{mm[1]}x{mm[2]}" if mm else msg
            elif msg.startswith("display mode reported to the title"):
                mm = re.search(r"width=(\d+) height=(\d+)", msg)
                out["facts"]["display_mode_reported"] = f"{mm[1]}x{mm[2]}" if mm else msg
            elif "FSR" in msg and target.startswith("victory::run"):
                out["facts"]["fsr"] = msg[:300]
            elif msg.startswith("frame interval interval="):
                out["facts"]["frame_interval"] = msg[:120]
            elif msg == "host D3D12 device ready":
                out["markers"].setdefault("device_ready", t)
            elif msg.startswith("the title's arguments"):
                out["markers"].setdefault("title_started", t)
            elif msg.startswith("frame presented"):
                out["markers"].setdefault("first_present", t)
            elif msg.startswith("video memory as the system counts it"):
                out["facts"].setdefault("video_memory_at_swapchain", msg[:400])
            elif msg.startswith("the system changed the budget"):
                out["budget_changes"].append((t, msg[:200]))
            elif msg.startswith("frame trace:"):
                out["facts"]["frame_trace"] = msg[:200]
    out["warn_kinds"] = out["warn_kinds"].most_common(12)
    return out


# --- helpers -----------------------------------------------------------------------


def series(tel, path):
    """(t, value) for a dotted key path in telemetry records."""
    keys = path.split(".")
    out = []
    for r in tel:
        v = r
        for k in keys:
            v = v.get(k) if isinstance(v, dict) else None
            if v is None:
                break
        if isinstance(v, (int, float)):
            out.append((r["t"], v))
    return out


def extremes(tel, path, fn=max):
    s = series(tel, path)
    if not s:
        return None, None
    t, v = fn(s, key=lambda x: x[1])
    return v, t


def hms(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "-"


def r1(x):
    return None if x is None else round(x, 1)


def r2(x):
    return None if x is None else round(x, 2)


def bootstrap_median_ci(a, b, n=1000, seed=1):
    """95% interval of median(b) - median(a) by resampling."""
    if len(a) < 5 or len(b) < 5:
        return None
    rnd = random.Random(seed)
    diffs = []
    for _ in range(n):
        sa = [a[rnd.randrange(len(a))] for _ in a]
        sb = [b[rnd.randrange(len(b))] for _ in b]
        diffs.append(C.median(sb) - C.median(sa))
    diffs.sort()
    return diffs[int(0.025 * n)], diffs[int(0.975 * n)]


# --- frames -----------------------------------------------------------------------------


def frame_stats(frames, label):
    """Exact frame-time statistics of a run of presents."""
    iv = [f["ms"] for f in frames if f["ms"] is not None and f["ms"] > 0]
    if len(iv) < 30:
        return None
    total = sum(iv)
    worst = sorted(iv, reverse=True)
    n1 = max(1, len(iv) // 100)
    n01 = max(1, len(iv) // 1000)
    return {
        "label": label, "frames": len(iv), "seconds": round(total / 1000, 1),
        "avg_fps": round(1000 * len(iv) / total, 2),
        "p50_ms": r2(C.pct(iv, 0.5)), "p90_ms": r2(C.pct(iv, 0.9)), "p95_ms": r2(C.pct(iv, 0.95)),
        "p99_ms": r2(C.pct(iv, 0.99)), "p999_ms": r2(C.pct(iv, 0.999)), "max_ms": r2(worst[0]),
        "low1_fps": round(1000 / (sum(worst[:n1]) / n1), 2),
        "low01_fps": round(1000 / (sum(worst[:n01]) / n01), 2),
        "over_50ms": sum(1 for x in iv if x > 50), "over_100ms": sum(1 for x in iv if x > 100),
        "over_250ms": sum(1 for x in iv if x > 250), "over_1s": sum(1 for x in iv if x > 1000),
    }


def stutters(frames):
    """Frames much longer than the ones before them: over 2x the median of
    the previous 30 and over STUTTER_MS."""
    out = []
    window = []
    for i, f in enumerate(frames):
        ms = f["ms"]
        if ms is None:
            continue
        if len(window) >= 10:
            med = C.median(window)
            if ms > 2 * med and ms > STUTTER_MS:
                out.append((i, med))
        window.append(ms)
        if len(window) > 30:
            window.pop(0)
    return out


def attribution(f):
    """What the time of one frame went to, from the trace's counters."""
    ms = f["ms"] or 0
    if ms <= 0:
        return "unknown"
    if f["gpu"] >= 0.5 * ms:
        return "waiting for the GPU"
    if f["pace"] >= 0.3 * ms:
        return "frame clock (pacing sleep)"
    if f["cpu"] >= 0.5 * ms:
        return "preparing submissions (CPU)"
    if f["move"] >= 0.3 * ms:
        return "moving title pages"
    return "title CPU work or waits not timed by the trace"


# --- the analysis ---------------------------------------------------------------------------


def classify_outcome(d, meta, ev, kern, log, exit_rec, rec):
    """What ended the session, most specific first, with evidence."""
    evidence = []
    closes = [e for e in ev if e.get("ev") == "close_requested"]
    signals = [e for e in ev if e.get("ev") == "close_signal"]
    failures = [e for e in ev if e.get("ev") == "game_failure"]
    kevents = [e for e in ev if e.get("ev") == "kernel"]
    unhandled = [x for x in (log or {}).get("exceptions", []) if x["kind"] == "unhandled"]
    oom = [k for k in kevents if k.get("kind") == "oom"]
    eo = [k for k in kevents if k.get("kind") == "earlyoom_kill"]
    gpu_reset = [k for k in kevents if k.get("kind") in ("gpu_reset", "gpu_fault")]
    # Recovered sessions: what the journal says of the boot's end.
    if rec and rec.get("boot_end") and not rec["boot_end"].get("clean_shutdown") and rec["boot_end"].get(
            "related_to_session", True):
        rk = C.read_jsonl(d / "recovered-kernel.jsonl")
        roo = [k for k in rk if re.search(r"Out of memory|oom-kill|Killed process", k["msg"])]
        story = rec.get("scope") or {}
        for line in story.get("oom", [])[:4]:
            evidence.append(line)
        if story.get("started_t") and rec.get("last_sample_t") and story.get("ended_t") is None:
            evidence.append(f"the game's scope {story.get('unit')} started {hms(story['started_t'])} and never ended "
                            "before the boot did")
        rgpu = [k for k in rk if re.search(r"amdgpu.*(reset|timeout|fault)", k["msg"], re.I)]
        for k in (roo + rgpu)[:6]:
            evidence.append(f"{hms(k['t'])} {k['src']}: {k['msg'][:160]}")
        be = rec["boot_end"]
        evidence.append(f"last data {hms(rec.get('last_sample_t') or (log or {}).get('last_t'))}; the boot's journal "
                        f"ends {hms(be.get('last_entry_t'))} with no shutdown")
        victims = [re.search(r"Killed process \d+ \(([^)]+)\)", k["msg"]) for k in rk]
        victims = [(k["t"], v[1]) for k, v in zip(rk, victims) if v]
        if victims:
            evidence.append(f"the kernel OOM killer ran {len(victims)} times from {hms(victims[0][0])} to "
                            f"{hms(victims[-1][0])}, killing in order: " + ", ".join(v for _, v in victims[:10]))
        cause = "memory exhaustion (kernel OOM in the journal)" if roo else (
            "a GPU reset/fault" if rgpu else "unknown: nothing in the kernel log explains it")
        crashed = [x for x in (log or {}).get("exceptions", []) if x["kind"] == "unhandled"]
        text = f"system froze or lost power during the session; likely {cause}"
        sig = None
        if crashed:
            x = crashed[0]
            sig = signature(x)
            gap = (victims[0][0] - x["t"]) / 60 if victims and x["t"] else None
            text = (f"VIctory crashed ({sig}) at {hms(x['t'])}, the process stayed alive"
                    + (f" for {gap:.0f} min" if gap else "") + f", then the system froze; likely {cause}")
            evidence.insert(0, f"{hms(x['t'])} unhandled exception {x['code']} at {x['at']}; the log stops there")
        return {"class": "system_freeze", "text": text, "confidence": "high" if roo else "low", "evidence": evidence,
                "oom_victims": [v for _, v in victims], **({"signature": sig} if sig else {})}
    if rec and rec.get("boot_end") is None and not exit_rec and not (log and (log.get("exceptions") or log.get("device_removed"))):
        return {"class": "monitor_lost", "text": rec.get("verdict", "the session was not finalized"),
                "confidence": "low", "evidence": []}
    for c in closes:
        if c.get("reason") == "memory_guard":
            evidence.append(f"{hms(c['t'])} memory guard: {c.get('detail')}")
            return {"class": "closed_memory_guard",
                    "text": "closed by the monitor's memory guard to keep the system alive",
                    "confidence": "high", "evidence": evidence}
    if unhandled or failures:
        x = unhandled[0] if unhandled else None
        if x:
            sig = signature(x)
            evidence.append(f"{hms(x['t'])} unhandled exception {x['code']} at {x['at']} ({x.get('what') or ''})")
        else:
            sig = failures[0].get("kind")
            evidence.append(failures[0].get("line", "")[:200])
        how = ""
        if log and log.get("crash_exit"):
            how = "; it ended itself (crash exit)"
        elif signals:
            how = f"; the monitor closed it ({signals[-1].get('signal')})"
        elif closes:
            how = "; it ended within the grace period"
        kind = "device_removed" if (failures and failures[0].get("kind") == "device_removed" and not x) else "crash"
        text = (f"VIctory crash: {sig}" if kind == "crash" else "host GPU device removed") + how
        return {"class": kind, "text": text, "signature": sig, "confidence": "high", "evidence": evidence}
    if log and log.get("device_removed"):
        evidence.append(log["device_removed"][0]["line"])
        return {"class": "device_removed", "text": "host GPU device removed", "confidence": "high",
                "evidence": evidence}
    if oom or eo:
        for k in (oom + eo)[:4]:
            evidence.append(f"{hms(k['t'])} {k.get('src')}: {k.get('msg', '')[:160]}")
        return {"class": "killed_oom", "text": "killed under memory pressure (" + (
            "kernel OOM" if oom else "EarlyOOM") + ")", "confidence": "medium", "evidence": evidence}
    for c in closes:
        if c.get("reason") == "hang":
            return {"class": "hang", "text": "closed by the monitor: the game had stopped (hang)",
                    "confidence": "medium", "evidence": [c.get("detail", "")]}
    if gpu_reset:
        evidence += [k.get("msg", "")[:160] for k in gpu_reset[:3]]
    story = (rec or {}).get("scope") or {}
    if not exit_rec and story.get("ended_t"):
        return {"class": "ended", "text": f"the game's scope ended at {hms(story['ended_t'])} (exit code not recorded)",
                "confidence": "medium", "evidence": [story.get("end_msg") or ""] + evidence}
    if exit_rec:
        rc = exit_rec.get("rc")
        if rc == 0:
            return {"class": "clean_exit", "text": "the game exited normally (code 0)", "confidence": "high",
                    "evidence": evidence}
        sig = exit_rec.get("signal")
        return {"class": "exit_code", "text": f"the game ended with code {rc}" + (f" (signal {sig})" if sig else ""),
                "confidence": "medium", "evidence": evidence}
    return {"class": "unknown", "text": "no exit was recorded", "confidence": "low", "evidence": evidence}


def signature(x):
    at = re.sub(r"-[0-9a-f]{16}\.dll", ".dll", x["at"])
    return f"{x['code']}@{at}"


def window_stats(log):
    """The 5-second frame-rate lines (always present in release builds),
    with the card-clock line of the same batch."""
    frames = log["stats"].get("frame", []) if log else []
    clock = log["stats"].get("clock", []) if log else []
    sender = log["stats"].get("sender", []) if log else []
    out = []
    for t, f in frames:
        c = min(clock, key=lambda x: abs(x[0] - t), default=None)
        busy = c[1].get("busy_percent") if c and abs(c[0] - t) < 3 else None
        out.append({"t": t, **{k: v for k, v in f.items() if isinstance(v, float)}, "busy": busy})
    return out, sender


def code_index(src_root):
    """Thread names VIctory sets, and where."""
    idx = {}
    if not src_root:
        return idx
    for base in ("crates", "apps"):
        root = Path(src_root) / base
        if not root.is_dir():
            continue
        for p in root.rglob("*.rs"):
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            for m in re.finditer(r'\.name\((?:format!\()?"([^"{]+)', text):
                line = text.count("\n", 0, m.start()) + 1
                idx.setdefault(m[1], f"{p.relative_to(src_root)}:{line}")
    return idx


def thread_source(name, idx):
    """A thread's comm (cut at 15 characters by Linux) to where it is made."""
    if name in idx:
        return idx[name]
    for k, v in idx.items():
        if k.startswith(name) or name.startswith(k.rstrip("-")):
            return v
    return None


CODE = {
    "gpu": ["crates/victory-gpu/src/host.rs (submission and its wait: `submission_us`, `SUBMISSION_US`)",
            "crates/victory-gpu/src/queue/behind.rs (submissions sent ahead)"],
    "prep": ["crates/victory-gpu/src/host.rs (preparing submissions)",
             "crates/victory-gpu/src/list/thin.rs (list calls translated by our threads)"],
    "copy": ["crates/victory-gpu/src/host.rs (`PREPARING`: title memory copies)", "crates/victory-gpu/src/shadow.rs"],
    "texture": ["crates/victory-gpu/src/texture.rs", "crates/victory-gpu/src/texlate.rs",
                "crates/victory-gpu/src/descriptor/host.rs"],
    "migration": ["crates/victory-gpu/src/um/residency.rs (promotion/demotion policy)",
                  "crates/victory-gpu/src/um.rs (`CARD_KEPT_FOR_HOST`, the title's VRAM budget)"],
    "pipelines": ["crates/victory-gpu/src/pipeline/make.rs", "crates/victory-gpu/src/pipeline/library.rs"],
    "pacing": ["crates/victory-gpu/src/frame.rs (`VICTORY_FRAME_INTERVAL_MS`, default 10 ms)",
               "crates/victory-loader/src/frame_rate.rs"],
    "crash": ["crates/victory-loader/src/crash.rs (reports)",
              "crates/victory-hle/src/modules/kernel.rs (`end_after_crash`, `VICTORY_CRASH_EXIT_S`)"],
}


def analyze(d, quiet=False):
    d = Path(d)
    meta = C.read_json(d / C.META, {})
    tel = C.read_jsonl(d / C.TELEMETRY)
    ev = C.read_jsonl(d / C.EVENTS)
    kern = C.read_jsonl(d / C.KERNEL)
    exit_rec = C.read_json(d / C.EXIT)
    rec = C.read_json(d / C.RECOVERED)
    log = parse_log(d / C.GAME_LOG)
    ft = frametrace.read(d / C.FRAMES)
    frames = ft["frames"] if ft else []
    env = meta.get("env", {})
    src = (meta.get("git", {}).get("binary_source") or meta.get("git", {}).get("repo") or {}).get("path")
    idx = code_index(src)

    s = {"id": meta.get("id", d.name), "mode": meta.get("mode"), "analyzed": C.now_iso(),
         "start": meta.get("created"), "start_iso": meta.get("created_iso")}
    story = (rec or {}).get("scope") or {}
    ends = [tel[-1]["t"] if tel else None, (exit_rec or {}).get("t"), log and log.get("last_t"), story.get("ended_t")]
    if (rec or {}).get("boot_end", {}).get("related_to_session") and not story.get("ended_t"):
        ends.append(rec["boot_end"].get("last_entry_t"))
    t_end = max([x for x in ends if x] or [meta.get("created", 0)])
    s["end"] = t_end
    s["duration_s"] = round(t_end - meta.get("created", t_end), 1)

    # Configuration and what the binary and log say about it.
    cfg = dict(meta.get("config", {}))
    facts = (log or {}).get("facts", {})
    s["config"] = cfg
    s["build"] = {"exe_sha256": meta.get("launch", {}).get("exe", {}).get("sha256", "")[:16],
                  "build_id": ((log or {}).get("build") or {}).get("id", "")[:16],
                  "source": meta.get("git", {}).get("binary_source") or meta.get("git", {}).get("repo")}
    s["knobs_not_read"] = meta.get("knobs", {}).get("not_read_by_binary", [])
    s["resolution"] = {"requested_output": env.get("VICTORY_OUTPUT"), "swapchain": facts.get("swapchain"),
                       "fullscreen": facts.get("fullscreen"), "display_mode_reported": facts.get("display_mode_reported"),
                       "screen": (meta.get("hardware", {}).get("display") or {}).get("screen"),
                       "render_scale": env.get("VICTORY_RENDER_SCALE"), "upscaler": env.get("VICTORY_UPSCALER"),
                       "fsr": facts.get("fsr")}
    s["outcome"] = classify_outcome(d, meta, ev, kern, log, exit_rec, rec)

    # Startup.
    mk = (log or {}).get("markers", {})
    t0 = meta.get("created")
    stages = {}
    for k in ("pipelines_checked", "pipelines_ready", "device_ready", "title_started", "swapchain", "first_present"):
        if mk.get(k):
            stages[k] = round(mk[k] - t0, 1) if t0 else None
    ws, sender = window_stats(log)
    first_game = next((w for w in ws if (w.get("draws") or 0) >= GAMEPLAY_DRAWS), None)
    if first_game:
        stages["first_gameplay_window"] = round(first_game["t"] - t0, 1) if t0 else None
    # Black screens: presenting with (almost) nothing drawn, for a long time.
    dark = []
    run = None
    for w in ws:
        if (w.get("draws") or 0) < 2:
            run = run or [w["t"], w["t"]]
            run[1] = w["t"]
        else:
            if run and run[1] - run[0] >= 20:
                dark.append(run)
            run = None
    if run and run[1] - run[0] >= 20:
        dark.append(run)
    stages["presenting_nothing_drawn_spans"] = [{"from": hms(a), "seconds": round(b - a + 5)} for a, b in dark]
    s["startup"] = stages
    s["pipelines"] = {k: facts.get(k) for k in ("pipelines_known", "pipelines_made", "native_pipelines") if facts.get(k)}

    # Frame rate: exact from the trace, else from the 5 s windows.
    perf = {}
    if frames:
        game = [f for f in frames if f["draws"] >= GAMEPLAY_DRAWS]
        perf["source"] = "frame trace (every present, measured)"
        perf["all"] = frame_stats(frames, "all presents")
        perf["gameplay"] = frame_stats(game, f"presents with >= {GAMEPLAY_DRAWS} draws")
        st = stutters(frames)
        gp_seconds = (perf["gameplay"] or {}).get("seconds") or 0
        rows = []
        cause = Counter()
        for i, med in st:
            f = frames[i]
            a = attribution(f)
            cause[a] += 1
            rows.append({"t": hms(f["t"]), "ms": r1(f["ms"]), "typical_ms": r1(med), "gpu_ms": r1(f["gpu"]),
                         "cpu_ms": r1(f["cpu"]), "pace_ms": r1(f["pace"]), "move_ms": r1(f["move"]),
                         "pages_up": f["up"], "pages_down": f["down"], "draws": f["draws"], "attributed": a, "_t": f["t"]})
        rows.sort(key=lambda r: -r["ms"])
        perf["stutters"] = {"count": len(st), "per_min_gameplay": round(60 * len(st) / gp_seconds, 2) if gp_seconds else None,
                            "attributed": dict(cause), "worst": rows[:12]}
        perf["_stutter_times"] = [frames[i]["t"] for i, _ in st]
        # Where the frame time goes in gameplay (sums over the trace).
        if game:
            tot = sum(f["ms"] or 0 for f in game)
            perf["time_split_gameplay"] = {
                "waiting_for_gpu_pct": r1(100 * sum(f["gpu"] for f in game) / tot) if tot else None,
                "preparing_submissions_pct": r1(100 * sum(f["cpu"] for f in game) / tot) if tot else None,
                "frame_clock_sleep_pct": r1(100 * sum(f["pace"] for f in game) / tot) if tot else None,
                "moving_pages_pct": r1(100 * sum(f["move"] for f in game) / tot) if tot else None,
                "note": "sums of per-thread counters: they can overlap each other and need not add up to 100",
            }
            classes = Counter(attribution(f) for f in game if f["ms"])
            perf["frames_by_limit"] = {k: round(100 * v / len(game), 1) for k, v in classes.most_common()}
            perf["draws_median_gameplay"] = C.median([f["draws"] for f in game])
    if ws:
        gw = [w for w in ws if (w.get("draws") or 0) >= GAMEPLAY_DRAWS]
        def med(key, rows):
            v = [w[key] for w in rows if isinstance(w.get(key), float)]
            return r2(C.median(v)) if v else None
        perf["windows"] = {
            "source": "5 s frame-rate lines in the log (measured averages; no per-frame detail)",
            "count": len(ws), "gameplay_count": len(gw),
            "fps_median_gameplay": med("fps", gw), "fps_p10_gameplay": r2(C.pct([w["fps"] for w in gw], 0.1)) if gw else None,
            "fps_p90_gameplay": r2(C.pct([w["fps"] for w in gw], 0.9)) if gw else None,
            "fps_min_gameplay": r2(min((w["fps"] for w in gw), default=0)) if gw else None,
            "fps_median_all": med("fps", ws),
            "frame_ms": med("frame_ms", gw), "preparing_ms": med("preparing_ms", gw), "copy_ms": med("copy_ms", gw),
            "texture_ms": med("texture_ms", gw), "gpu_wait_ms": med("gpu_wait_ms", gw), "draws": med("draws", gw),
            "dropped_draws": med("dropped", gw), "card_busy_pct": med("busy", gw),
        }
        perf["_windows"] = [(w["t"], w.get("fps")) for w in gw]
    pacing = (log or {}).get("pacing", [])
    if pacing:
        bands = [0] * 7
        mx = 0
        for _, p in pacing:
            for i, n in enumerate(p.get("bands") or []):
                if i < 7:
                    bands[i] += n
            mx = max(mx, p.get("max_ms") or 0)
        tot = sum(bands) or 1
        perf["pacing_bands"] = {"source": "VICTORY_TIMER_LOG frame-begin bands", "lt12": bands[0], "lt20": bands[1],
                                "lt28": bands[2], "lt38": bands[3], "lt55": bands[4], "lt70": bands[5], "ge70": bands[6],
                                "ge55_pct": round(100 * (bands[5] + bands[6]) / tot, 2), "max_ms": mx}
    s["performance"] = perf

    # Bottleneck: from the trace if there is one, else from the windows.
    s["bottleneck"] = bottleneck(perf, tel, env)

    # Memory, GPU, CPU, disk from telemetry.
    s["memory"] = memory_summary(tel, meta, log)
    s["gpu"] = gpu_summary(tel, meta)
    s["cpu"] = cpu_summary(tel, idx)
    s["disk"] = disk_summary(tel)
    s["others"] = others_summary(tel)

    # Stutters against everything else.
    s["stutter_cooccurrence"] = cooccurrence(perf.get("_stutter_times", []), tel, frames, log)

    # Events.
    s["kernel_events"] = [{"t": hms(e["t"]), "kind": e.get("kind"), "src": e.get("src"), "msg": e.get("msg", "")[:200]}
                          for e in ev if e.get("ev") == "kernel"][:40]
    s["watchdog"] = [{"t": hms(e["t"]), "ev": e["ev"], **{k: v for k, v in e.items() if k not in ("t", "ev")}}
                     for e in ev if e.get("ev") in ("close_requested", "close_signal", "closed", "closed_itself",
                                                    "game_failure")]
    s["pressure_episodes"] = [{"t": hms(e["t"]), "level": e.get("level"), "why": e.get("why")}
                              for e in ev if e.get("ev") == "level"][:30]
    s["crash"] = crash_summary(log, s["outcome"], d)
    if rec:
        s["recovery"] = {k: rec.get(k) for k in ("verdict", "boot_end", "kernel_lines")}
        ls = rec.get("last_sample")
        if ls:
            s["recovery"]["last_state"] = {"t": hms(ls.get("t")), "mem": ls.get("m"), "gpu": ls.get("gpu"),
                                           "psi": ls.get("psi"), "game": ls.get("g"), "lag_ms": ls.get("lag")}
        s["recovery"]["trend_before_end"] = trend(tel)
    if s["outcome"]["class"] in ("system_freeze", "killed_oom", "closed_memory_guard"):
        s.setdefault("recovery", {})["trend_before_end"] = trend(tel)

    # The monitor's own cost.
    end = next((e for e in reversed(ev) if e.get("ev") == "sampler_end"), None)
    s["monitor"] = {"level": meta.get("monitor", {}).get("level"), "samples": len(tel),
                    "overhead": end.get("overhead") if end else None,
                    "gaps": gaps(tel), "capabilities_missing": {k: v for k, v in meta.get("capabilities", {}).items()
                                                                if v not in ("ok",) and not k.startswith("drm") and "layout" not in k}}
    if frames:
        s["monitor"]["frame_trace"] = {"presents": len(frames), "anchors": ft["anchors"]}
    elif facts.get("frame_trace") is None:
        s["monitor"]["frame_trace"] = "absent: this binary has no frame trace (build from a tree with frametrace.rs)"

    s["recommendations"] = recommend(s, meta, log, tel)
    s["headline"] = headline(s)
    for k in [k for k in perf if k.startswith("_")]:
        perf.pop(k)
    C.write_json(d / C.SUMMARY, s)
    (d / C.REPORT).write_text(render(s, meta, log))
    if not quiet:
        print((d / C.REPORT).read_text())
    return s


def bottleneck(perf, tel, env):
    ev = []
    split = perf.get("time_split_gameplay")
    w = perf.get("windows") or {}
    interval = env.get("VICTORY_FRAME_INTERVAL_MS")
    try:
        cap_fps = 1000.0 / float(interval) if interval not in (None, "", "title", "0") else 100.0
    except ValueError:
        cap_fps = None
    fps = ((perf.get("gameplay") or {}).get("avg_fps")) or w.get("fps_median_gameplay")
    hw_act = [v for _, v in series(tel, "gpu.act")]
    if not fps:
        return {"class": "insufficient data", "confidence": "none",
                "evidence": ["no gameplay frames (draws per frame never reached the gameplay threshold)"]}
    if split:
        g, c, p = split["waiting_for_gpu_pct"] or 0, split["preparing_submissions_pct"] or 0, split["frame_clock_sleep_pct"] or 0
        ev.append(f"gameplay frame time: {g}% waiting for the GPU, {c}% preparing submissions, {p}% frame-clock sleep (trace, measured)")
        if p >= 25 and cap_fps and fps >= 0.9 * cap_fps:
            return {"class": "frame clock cap", "confidence": "high", "evidence": ev + [
                f"{fps:.1f} fps against a cap of {cap_fps:.0f} (VICTORY_FRAME_INTERVAL_MS)"]}
    busy = w.get("card_busy_pct")
    gw = w.get("gpu_wait_ms")
    fms = w.get("frame_ms")
    prep = (w.get("preparing_ms") or 0) + (w.get("copy_ms") or 0)
    if busy is not None:
        ev.append(f"card clock busy {busy}% (renderer's fence timeline, median of gameplay windows)")
    if hw_act:
        ev.append(f"GPU hardware activity median {C.median(hw_act):.0f}% (gpu_metrics, whole session)")
    if fms:
        ev.append(f"per frame: {fms} ms total, {w.get('preparing_ms')} ms preparing, {w.get('copy_ms')} ms copying, "
                  f"{gw} ms waiting for the GPU (5 s windows)")
    # The card clock counts the time the card had unfinished work: with
    # submissions sent ahead the submitting thread seldom waits, so a card
    # that is never idle is the GPU-bound sign on its own.
    gpu_bound = (split and (split["waiting_for_gpu_pct"] or 0) >= 40) or (busy is not None and busy >= 95) or (
        busy is not None and busy >= 90 and gw is not None and fms and gw >= 0.15 * fms)
    cpu_prep = (split and (split["preparing_submissions_pct"] or 0) >= 40) or (
        busy is not None and busy < 75 and fms and prep >= 0.4 * fms)
    if gpu_bound and not cpu_prep:
        return {"class": "GPU-bound", "confidence": "medium" if split else "low", "evidence": ev}
    if cpu_prep and not gpu_bound:
        return {"class": "CPU-bound in submission preparation", "confidence": "medium" if split else "low", "evidence": ev}
    if busy is not None and busy < 75 and not cpu_prep:
        return {"class": "CPU-bound in the title or waits outside the timed paths (inferred)", "confidence": "low",
                "evidence": ev + ["the card is idle a quarter of the time and the timed submission work is small"]}
    return {"class": "mixed / unclear", "confidence": "low", "evidence": ev}


def memory_summary(tel, meta, log):
    out = {}
    tot = meta.get("system_before", {}).get("mem_mib", {})
    swap_total = tot.get("SwapTotal", 0)
    v, t = extremes(tel, "m.avail", min)
    out["mem_available_min_mib"], out["mem_available_min_at"] = v, hms(t)
    s = [(r["t"], swap_total - r["m"]["swapfree"]) for r in tel if "m" in r and "swapfree" in r["m"]]
    if s:
        t, v = max(s, key=lambda x: x[1])
        out["swap_used_max_mib"], out["swap_used_max_at"] = v, hms(t)
        out["swap_used_at_start_mib"] = s[0][1]
    for key, path in [("gtt_max_mib", "gpu.gtt"), ("vram_max_mib", "gpu.vram"), ("vis_vram_max_mib", "gpu.vis"),
                      ("scope_max_mib", "g.cg"), ("scope_swap_max_mib", "g.cgsw"), ("game_rss_max_mib", "g.rss"),
                      ("game_anon_max_mib", "g.anon"), ("game_shmem_max_mib", "g.shm"), ("game_swap_max_mib", "g.swap"),
                      ("drm_gtt_max_mib", "drm.gtt"), ("drm_vram_max_mib", "drm.vram"),
                      ("swap_in_max_mib_s", "vm.sin"), ("swap_out_max_mib_s", "vm.sout"),
                      ("psi_mem_some_max_pct", "psi.ms"), ("psi_mem_full_max_pct", "psi.mf"),
                      ("psi_io_some_max_pct", "psi.is"), ("major_faults_max_s", "vm.majf"),
                      ("direct_reclaim_scan_max_s", "vm.scan_d")]:
        v, t = extremes(tel, path)
        if v is not None:
            out[key] = v
            if key in ("gtt_max_mib", "vram_max_mib", "psi_mem_full_max_pct", "swap_in_max_mib_s"):
                out[key.replace("_max", "_max_at").replace("_mib_s", "").replace("_mib", "").replace("_pct", "")] = hms(t)
    ins = series(tel, "vm.sin")
    if len(ins) > 1:
        out["swap_in_total_mib"] = round(sum(v for _, v in ins) * (ins[-1][0] - ins[0][0]) / max(1, len(ins) - 1), 1)
    gpus = meta.get("hardware", {}).get("gpus", [])
    dg = next((g for g in gpus if g["pci"] == meta.get("hardware", {}).get("dgpu")), None)
    if dg:
        out["gtt_limit_mib"] = dg["gtt_mib"]
        out["vram_total_mib"] = dg["vram_mib"]
        if out.get("gtt_max_mib") is not None:
            out["gtt_headroom_min_mib"] = dg["gtt_mib"] - out["gtt_max_mib"]
    out["memory_cap_mib"] = meta.get("launch", {}).get("memory_cap_mib")
    out["ttm_pages_limit_mib"] = (meta.get("sysctl", {}).get("ttm.pages_limit") or 0) * 4096 >> 20 or None
    ev = [r["g"].get("ev") for r in tel if r.get("g", {}).get("ev")]
    if ev:
        out["scope_memory_events"] = ev[-1]
    res = (log or {}).get("residency", [])
    if res:
        last = res[-1][1]
        first = res[0][1]
        span = res[-1][0] - res[0][0]
        out["residency"] = {
            "source": "page residency lines in the log (measured counters)",
            "title_paged_mb": last["paged_mb"], "on_card_mb_last": last["card_mb"],
            "on_card_mb_max": max(r[1]["card_mb"] for r in res), "card_room_mb": last["room_mb"],
            "pages_up_total": last["up"], "pages_down_total": last["down_cold"] + last["down_room"] + last["down_touched"],
            "down_for_room": last["down_room"], "down_touched_by_cpu": last["down_touched"],
            "waiting_for_room_max": max(r[1]["held_back"] for r in res),
            "moving_seconds": last["moving_s"],
            "pages_up_per_s": round((last["up"] - first["up"]) / span, 1) if span > 0 else None,
            "moving_share_pct": round(100 * (last["moving_s"] - first["moving_s"]) / span, 2) if span > 0 else None,
        }
    uni = (log or {}).get("unified", [])
    if uni:
        out["unified_last"] = uni[-1][1]
    return out


def gpu_summary(tel, meta):
    out = {}
    act = [v for _, v in series(tel, "gpu.act")]
    if act:
        out["activity_median_pct"] = C.median(act)
        out["activity_p95_pct"] = C.pct(act, 0.95)
    for key, path in [("junction_max_c", "gpu.tj"), ("edge_max_c", "gpu.te"), ("mem_max_c", "gpu.tm"),
                      ("power_max_w", "gpu.pw")]:
        v, _ = extremes(tel, path)
        if v is not None:
            out[key] = v
    pw = [v for _, v in series(tel, "gpu.pw")]
    if pw:
        out["power_median_w"] = C.median(pw)
    sclk = [v for _, v in series(tel, "gpu.sclk") if v]
    if sclk:
        out["sclk_median_mhz"] = C.median(sclk)
    thr = Counter()
    n = 0
    for r in tel:
        bits = r.get("gpu", {}).get("thr")
        if bits is not None:
            n += 1
            for name in probe.throttle_names(bits):
                thr[name] += 1
    if n:
        out["throttle_share_pct"] = {k: round(100 * v / n, 1) for k, v in thr.most_common()}
    links = Counter((r["gpu"].get("lw"), r["gpu"].get("ls")) for r in tel if r.get("gpu", {}).get("ls"))
    if links:
        # Speed is in GT/s; the width field is the firmware's lane code, not a lane count.
        out["pcie_link_seen"] = [f"{s} GT/s (width code {w}): {c} samples" for (w, s), c in links.most_common(4)]
    asleep = sum(1 for r in tel if r.get("gpu", {}).get("asleep"))
    if asleep:
        out["asleep_samples"] = asleep
    gs = meta.get("system_before", {}).get("gpu") or {}
    if gs.get("pp_dpm_pcie"):
        out["pcie_states"] = gs["pp_dpm_pcie"]
    return out


def cpu_summary(tel, idx):
    out = {}
    u = [v for _, v in series(tel, "cpu.u")]
    if u:
        out["total_util_median_pct"] = r1(C.median(u))
    busiest = [max(r["cpu"]["c"]) for r in tel if r.get("cpu", {}).get("c")]
    if busiest:
        out["busiest_core_median_pct"] = C.median(busiest)
    v, _ = extremes(tel, "cpu.tc")
    if v is not None:
        out["tctl_max_c"] = v
    fr = [sum(x for x in r["cpu"]["f"] if x) / max(1, sum(1 for x in r["cpu"]["f"] if x)) for r in tel
          if r.get("cpu", {}).get("f")]
    if fr:
        out["avg_core_mhz_median"] = round(C.median(fr))
    gc = [v for _, v in series(tel, "g.cpu")]
    if gc:
        out["game_cpu_median_cores"] = round(C.median(gc) / 100, 2)
        out["game_cpu_max_cores"] = round(max(gc) / 100, 2)
    # Threads: mean share of one core over the samples that had them.
    acc = defaultdict(list)
    nthr = 0
    for r in tel:
        t = r.get("thr")
        if not t:
            continue
        nthr += 1
        for name, pct_, count in t["top"]:
            acc[name].append(pct_)
    if nthr:
        rows = sorted(((name, sum(v) / nthr, max(v)) for name, v in acc.items()), key=lambda x: -x[1])[:12]
        out["threads"] = [{"name": n, "mean_pct_of_core": round(m, 1), "max_pct": round(mx, 1),
                           "source": thread_source(n, idx)} for n, m, mx in rows]
    return out


def disk_summary(tel):
    out = {}
    for key, path in [("util_max_pct", "dsk.util"), ("await_max_ms", "dsk.aw"), ("read_max_mib_s", "dsk.r"),
                      ("write_max_mib_s", "dsk.w"), ("io_wait_max_pct", "cpu.io")]:
        v, _ = extremes(tel, path)
        if v is not None:
            out[key] = v
    return out


def others_summary(tel):
    cpu = defaultdict(list)
    rss = {}
    for r in tel:
        sy = r.get("sys")
        if not sy:
            continue
        for comm, pid, v in sy.get("cpu", []):
            cpu[comm].append(v)
        for comm, pid, v in sy.get("rss", []):
            rss[comm] = max(rss.get(comm, 0), v)
    return {"cpu_busiest": [[c, round(max(v), 1)] for c, v in sorted(cpu.items(), key=lambda kv: -max(kv[1]))[:6]],
            "rss_biggest_mib": sorted(rss.items(), key=lambda kv: -kv[1])[:6]}


def cooccurrence(stutter_times, tel, frames, log):
    """For each signal: how often it is present in seconds with a stutter
    against seconds without. A lead to follow, not a cause."""
    if len(stutter_times) < 5 or not tel:
        return {"note": "fewer than 5 stutters with a frame trace: nothing to compare" if stutter_times or frames
                else "no frame trace: stutter seconds unknown"}
    by_s = {int(r["t"]): r for r in tel}
    st_s = {int(t) for t in stutter_times}
    game_s = {int(f["t"]) for f in frames if f["draws"] >= GAMEPLAY_DRAWS}
    compiles = Counter(int(t) for t in (log or {}).get("compiles", []))
    moves = Counter()
    for f in frames:
        if f["up"] or f["down"]:
            moves[int(f["t"])] += f["up"] + f["down"]
    sigs = {
        "swap-in > 1 MiB/s": lambda r, s: (r.get("vm", {}).get("sin") or 0) > 1,
        "game major faults > 50/s": lambda r, s: (r.get("g", {}).get("majf") or 0) > 50,
        "memory PSI some > 1%": lambda r, s: (r.get("psi", {}).get("ms") or 0) > 1,
        "I/O PSI some > 5%": lambda r, s: (r.get("psi", {}).get("is") or 0) > 5,
        "disk busy > 50%": lambda r, s: (r.get("dsk", {}).get("util") or 0) > 50,
        "GPU activity > 97%": lambda r, s: (r.get("gpu", {}).get("act") or 0) > 97,
        "a CPU core > 95%": lambda r, s: max(r.get("cpu", {}).get("c") or [0]) > 95,
        "sampler late > 100 ms": lambda r, s: (r.get("lag") or 0) > 100,
        "shaders translated (log)": lambda r, s: compiles.get(s, 0) + compiles.get(s - 1, 0) > 0,
        "title pages moved > 64": lambda r, s: moves.get(s, 0) + moves.get(s - 1, 0) > 64,
    }
    seconds = [s for s in game_s if s in by_s]
    st = [s for s in st_s if s in by_s]
    if len(st) < 5 or len(seconds) < 30:
        return {"note": "too few gameplay seconds with telemetry"}
    rows = []
    for name, fn in sigs.items():
        a = sum(1 for s in st if fn(by_s[s], s))
        b = sum(1 for s in seconds if fn(by_s[s], s))
        pa, pb = a / len(st), b / len(seconds)
        rows.append({"signal": name, "in_stutter_seconds_pct": round(100 * pa, 1),
                     "in_gameplay_seconds_pct": round(100 * pb, 1),
                     "lift": round(pa / pb, 2) if pb > 0 else (None if a == 0 else float("inf")), "stutter_seconds": a})
    rows.sort(key=lambda r: -(r["lift"] or 0) if r["lift"] != float("inf") else -1e9)
    return {"stutter_seconds": len(st), "gameplay_seconds": len(seconds), "signals": rows,
            "note": "co-occurrence within the same second (or the one before), not causation"}


def crash_summary(log, outcome, d):
    out = {}
    if not log:
        return out
    exc = log.get("exceptions", [])
    if exc:
        out["exceptions"] = [{"t": hms(x["t"]), "kind": x["kind"], "code": x["code"], "at": x["at"], "what": x.get("what"),
                              "detail": x["detail"][:6]} for x in exc[:6]]
    if log.get("title_tail"):
        out["title_last_output"] = log["title_tail"][-10:]
    if log.get("errors"):
        out["errors_first"] = [{"t": hms(e["t"]), "target": e["target"], "msg": e["msg"][:200]} for e in log["errors"][:8]]
        out["errors_count"] = len(log["errors"])
    if log.get("crash_exit"):
        out["crash_exit"] = log["crash_exit"]["line"]
    # Has this signature been seen before, and under what configuration?
    sig = outcome.get("signature")
    if sig:
        seen = []
        for other in C.sessions():
            if other == d:
                continue
            s = C.read_json(other / C.SUMMARY)
            if s and s.get("outcome", {}).get("signature") == sig:
                seen.append({"id": other.name, "config": s.get("config", {})})
        out["signature_history"] = {"signature": sig, "earlier_sessions": len(seen), "sessions": seen[-8:]}
    return out


def trend(tel, seconds=120):
    """The last minutes before the end, every 10 s: the state the system was
    in as it went."""
    if not tel:
        return []
    end = tel[-1]["t"]
    rows = []
    last_bucket = None
    for r in tel:
        if r["t"] < end - seconds:
            continue
        b = int((r["t"] - end) // 10)
        if b == last_bucket and r is not tel[-1]:
            continue
        last_bucket = b
        m, g, psi, vm = r.get("m", {}), r.get("gpu", {}), r.get("psi", {}), r.get("vm", {})
        rows.append({"t": hms(r["t"]), "avail": m.get("avail"), "swapfree": m.get("swapfree"), "gtt": g.get("gtt"),
                     "vram": g.get("vram"), "psi_mem_full": psi.get("mf"), "swap_in": vm.get("sin"),
                     "scope": r.get("g", {}).get("cg"), "lag_ms": r.get("lag"), "level": r.get("lvl")})
    return rows


def gaps(tel):
    out = []
    for a, b in zip(tel, tel[1:]):
        if b["t"] - a["t"] > 5:
            out.append({"from": hms(a["t"]), "seconds": round(b["t"] - a["t"], 1)})
    return out[:20]


# --- recommendations ---------------------------------------------------------------


def recommend(s, meta, log, tel):
    recs = []

    def add(kind, text, evidence, confidence, code=None):
        recs.append({"kind": kind, "text": text, "evidence": evidence, "confidence": confidence,
                     **({"code": code} if code else {})})

    if s["knobs_not_read"]:
        add("launch", f"Remove or rename {', '.join(s['knobs_not_read'])}: this victory.exe never reads them, so they "
            "change nothing (they may describe something you expect to be on, such as frame generation).",
            ["the names do not occur in the binary or the launcher"], "high")
    out = s["outcome"]
    mem = s["memory"]
    perf = s["performance"]
    if out["class"] in ("crash",) and s["crash"].get("signature_history"):
        h = s["crash"]["signature_history"]
        if h["earlier_sessions"]:
            keys = Counter()
            for x in h["sessions"]:
                for k, v in (x.get("config") or {}).items():
                    keys[(k, v)] += 1
            common = [f"{k}={v}" for (k, v), n in keys.items() if n == len(h["sessions"]) and s["config"].get(k) == v]
            add("launch", f"This crash ({h['signature']}) also ended {h['earlier_sessions']} earlier session(s). "
                + (f"All of them shared: {', '.join(common[:6])}. Try a session that changes one of these." if common else ""),
                [f"sessions: {', '.join(x['id'] for x in h['sessions'][-4:])}"], "medium" if h["earlier_sessions"] >= 2 else "low",
                CODE["crash"])
    if out["class"] == "crash":
        add("code", "The crash is in title code (the address is inside the title image, not VIctory). The cause is usually "
            "something VIctory gave the title earlier (a null result from an import, a missing resource, unmapped memory): "
            "look at the log lines just before the exception and at the title's last output in this report.",
            [e for e in out.get("evidence", [])][:2], "medium", CODE["crash"])
    gtt_max, gtt_lim = mem.get("gtt_max_mib"), mem.get("gtt_limit_mib")
    if gtt_max and gtt_lim and gtt_max >= 0.95 * gtt_lim:
        add("launch", f"GTT reached {gtt_max} of {gtt_lim} MiB. GTT is the scarce pool here: more GTT pressure means failed "
            "driver allocations (device removed) or kernel OOM. Lower the output or render size, or the Series X profile, "
            "before raising anything else. Raising the GTT/TTM limit only helps with free system RAM to back it.",
            [f"GTT peak at {mem.get('gtt_max_at')}", f"MemAvailable minimum {mem.get('mem_available_min_mib')} MiB"], "high")
    total = meta.get("system_before", {}).get("mem_mib", {}).get("MemTotal") or 1
    av = mem.get("mem_available_min_mib")
    if av is not None and av < 0.12 * total:
        big = [f"{c} {r} MiB" for c, r in s["others"].get("rss_biggest_mib", [])[:4]]
        add("launch", f"System RAM ran low (MemAvailable down to {av} MiB, EarlyOOM acts at about {int(0.10 * total)} MiB). "
            "Close other large programs before playing" + (f" (biggest during the session: {', '.join(big)})" if big else "") + ".",
            [f"at {mem.get('mem_available_min_at')}"], "high")
    co = s.get("stutter_cooccurrence", {}).get("signals") or []
    top = [r for r in co if r["stutter_seconds"] >= 3 and r["lift"] and r["lift"] >= 2]
    for r in top[:3]:
        name = r["signal"]
        code = None
        text = f"Stutters coincide with '{name}' ({r['in_stutter_seconds_pct']}% of stutter seconds against {r['in_gameplay_seconds_pct']}% of gameplay seconds)."
        if "shader" in name:
            text += " Shaders were translated during play: run `./run.sh warm` to prepare them ahead."
            code = CODE["pipelines"]
        elif "pages moved" in name:
            text += " Title-memory migration runs during those frames."
            code = CODE["migration"]
        elif "swap" in name or "major" in name or "PSI" in name:
            text += " Memory is being paged back in: more free RAM or a smaller working set should help."
        add("code" if code else "launch", text, ["co-occurrence, not a proven cause"], "low", code)
    b = s["bottleneck"]
    w = perf.get("windows") or {}
    if b["class"] == "GPU-bound":
        add("launch", "The GPU is the limit in gameplay: a lower render size (VICTORY_RENDER_SCALE 0.5–1.0, the Series S profile, "
            "a lower VICTORY_OUTPUT) is what raises the frame rate.", b["evidence"][:3], b["confidence"], CODE["gpu"])
    elif b["class"].startswith("CPU-bound in submission"):
        add("code", "Preparing submissions takes most of the frame: the submission path is the place to optimise "
            "(fewer or cheaper title-memory copies, cheaper list translation).", b["evidence"][:3], b["confidence"],
            CODE["prep"] + CODE["copy"])
    elif b["class"] == "frame clock cap":
        add("launch", "The frame rate sits at the frame clock's cap: VICTORY_FRAME_INTERVAL_MS sets it (10 ms, 100 fps by default).",
            b["evidence"][:2], "high", CODE["pacing"])
    if w.get("copy_ms") and w.get("frame_ms") and w["copy_ms"] >= 0.25 * w["frame_ms"]:
        add("code", f"Title memory copies take {w['copy_ms']} of {w['frame_ms']} ms per frame.", ["5 s windows"], "medium", CODE["copy"])
    if w.get("dropped_draws"):
        add("code", f"{w['dropped_draws']} draws per frame are dropped (no host pipeline or refused): the scene renders "
            "incompletely, which also makes frame-rate comparisons with other builds unfair.", ["5 s windows"], "high",
            CODE["pipelines"])
    res = mem.get("residency") or {}
    if res.get("down_for_room") or res.get("waiting_for_room_max"):
        add("code", f"Title pages were pushed off the card for room ({res.get('down_for_room')} pages) or waited for room "
            f"(up to {res.get('waiting_for_room_max')}): the title's VRAM budget ({res.get('card_room_mb')} MB) is too small "
            "for this scene.", ["page residency lines"], "medium", CODE["migration"])
    if res.get("moving_share_pct") and res["moving_share_pct"] > 5:
        add("code", f"Moving title pages takes {res['moving_share_pct']}% of wall time on its thread.", ["page residency lines"],
            "medium", CODE["migration"])
    for t in (s["cpu"].get("threads") or [])[:3]:
        if t["mean_pct_of_core"] >= 85:
            add("code", f"Thread '{t['name']}' keeps a whole core busy ({t['mean_pct_of_core']}% on average): it can limit the "
                "frame rate on its own however many cores are free.", [f"source: {t['source'] or 'not a named VIctory thread'}"],
                "medium", [t["source"]] if t["source"] else None)
    thr = s["gpu"].get("throttle_share_pct") or {}
    hot = {k: v for k, v in thr.items() if k.startswith(("TEMP", "PROCHOT", "VRHOT")) and v >= 10}
    if hot:
        add("system", f"The GPU was held back by temperature limits ({', '.join(f'{k} {v}%' for k, v in hot.items())} of samples): "
            "cooling (a stand, clean fans, the laptop's performance profile) is worth frame rate.", ["gpu_metrics throttle_status"], "medium")
    victims = out.get("oom_victims") or []
    if len(victims) > 1:
        add("system", f"The kernel's OOM killer did not pick the game first: it killed {', '.join(victims[:-1][:6])} before "
            f"{victims[-1]}. Much of the game's memory is GPU memory (GTT), which its OOM score does not "
            "count, so the real consumer is killed last, after the system has already stalled. The monitor's memory guard "
            "now closes the game itself when memory PSI or available RAM reach critical levels (MONITOR_GUARD=0 disables it).",
            out.get("evidence", [])[-1:], "high")
    if out["class"] == "system_freeze" and out.get("signature"):
        add("code", "The freeze followed a crash: the crashed process lived on (the title's crash handler) and memory ran "
            "out meanwhile. VIctory now ends the process 10 s after an unhandled exception (VICTORY_CRASH_EXIT_S) and the "
            "monitor closes it after 15 s, so this chain should not recur with the new build.",
            [out["evidence"][0]], "high", CODE["crash"])
    if out["class"] in ("system_freeze", "killed_oom", "closed_memory_guard"):
        jd = meta.get("journald", {})
        if "default" in str(jd.get("sync_interval")):
            add("system", "The journal reaches the disk only every 5 minutes for ordinary messages, so a freeze can take the "
                "kernel's last words with it. A drop-in with SyncIntervalSec=15s keeps them: "
                "`sudo mkdir -p /etc/systemd/journald.conf.d && printf '[Journal]\\nSyncIntervalSec=15s\\n' | sudo tee "
                "/etc/systemd/journald.conf.d/sync.conf && sudo systemctl restart systemd-journald`.",
                [f"journald SyncIntervalSec: {jd.get('sync_interval')}"], "high")
        sysrq = meta.get("sysctl", {}).get("kernel.sysrq")
        if sysrq and sysrq.isdigit() and int(sysrq) != 1 and not int(sysrq) & 64:
            add("system", f"kernel.sysrq={sysrq} does not allow Alt+SysRq+F (the kernel's OOM killer on demand), which often "
                "ends a memory freeze without a power-off. `echo 'kernel.sysrq = 246' | sudo tee /etc/sysctl.d/90-sysrq.conf "
                "&& sudo sysctl -p /etc/sysctl.d/90-sysrq.conf`.", [f"kernel.sysrq={sysrq}"], "high")
    lagmax = max((r.get("lag") or 0 for r in tel), default=0)
    if lagmax >= 1000:
        add("system", f"The monitor's samples were up to {lagmax:.0f} ms late: the whole system stalled at times.",
            ["sampler scheduling lag"], "medium")
    return recs


def headline(s):
    out = []
    p = s["performance"]
    g = p.get("gameplay") or {}
    w = p.get("windows") or {}
    if g:
        out.append(f"gameplay {g['avg_fps']} fps avg, 1% low {g['low1_fps']}, p99 {g['p99_ms']} ms, "
                   f"{(p.get('stutters') or {}).get('count', 0)} stutters")
    elif w.get("fps_median_gameplay"):
        out.append(f"gameplay {w['fps_median_gameplay']} fps (median of {w['gameplay_count']} 5 s windows)")
    m = s["memory"]
    if m.get("gtt_max_mib") is not None:
        out.append(f"peaks: GTT {m.get('gtt_max_mib')}/{m.get('gtt_limit_mib')} MiB, VRAM {m.get('vram_max_mib')} MiB, "
                   f"RAM available min {m.get('mem_available_min_mib')} MiB, swap {m.get('swap_used_max_mib')} MiB")
    out.append(f"bottleneck: {s['bottleneck']['class']} ({s['bottleneck']['confidence']} confidence)")
    if s["knobs_not_read"]:
        out.append(f"not read by the binary: {', '.join(s['knobs_not_read'])}")
    return out


# --- the report ------------------------------------------------------------------------


def table(rows, cols):
    if not rows:
        return ""
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        out.append("| " + " | ".join("" if r.get(c) is None else str(r.get(c)) for c in cols) + " |")
    return "\n".join(out) + "\n"


def kvtable(d):
    rows = [{"key": k, "value": v} for k, v in d.items() if v not in (None, "", [], {})]
    return table(rows, ["key", "value"])


def render(s, meta, log):
    L = []
    o = s["outcome"]
    L.append(f"# Session {s['id']}\n")
    L.append(f"{s.get('start_iso')} · {C.fmt_s(s['duration_s'])} · mode `{s['mode']}` · monitor `{s['monitor']['level']}`\n")
    L.append(f"**Outcome:** {o['text']} (confidence: {o['confidence']})\n")
    for e in o.get("evidence", [])[:6]:
        L.append(f"- {e}")
    L.append("")
    L.append("## At a glance\n")
    for h in s["headline"]:
        L.append(f"- {h}")
    L.append("")
    L.append("## Configuration\n")
    cfg = dict(s["config"])
    r = s["resolution"]
    cfg.update({"swapchain (log)": r.get("swapchain"), "full screen (log)": r.get("fullscreen"),
                "display mode told to the title": r.get("display_mode_reported"), "screen": r.get("screen"),
                "FSR (log)": r.get("fsr"), "exe sha256": s["build"]["exe_sha256"], "build id": s["build"]["build_id"]})
    src = s["build"].get("source") or {}
    if src:
        cfg["source"] = f"{src.get('describe')} {src.get('path')}" + (f" (dirty: {', '.join(src.get('dirty_files', [])[:6])})"
                                                                       if src.get("dirty_files") else "")
    L.append(kvtable(cfg))
    if s["knobs_not_read"]:
        L.append(f"> Set but not read by this binary: `{'`, `'.join(s['knobs_not_read'])}`\n")
    L.append("## Startup (seconds from launch)\n")
    st = dict(s["startup"])
    dark = st.pop("presenting_nothing_drawn_spans", [])
    L.append(kvtable(st))
    if dark:
        L.append("Presenting with nothing drawn for long spans (black or loading screen): " +
                 ", ".join(f"{x['from']} for {x['seconds']} s" for x in dark) + "\n")
    for k, v in s.get("pipelines", {}).items():
        L.append(f"- {v}")
    L.append("")
    p = s["performance"]
    L.append("## Frame rate and pacing\n")
    if p.get("source"):
        L.append(f"Source: {p['source']}.\n")
        rows = [x for x in (p.get("gameplay"), p.get("all")) if x]
        L.append(table(rows, ["label", "frames", "seconds", "avg_fps", "low1_fps", "low01_fps", "p50_ms", "p90_ms",
                              "p99_ms", "p999_ms", "max_ms", "over_50ms", "over_100ms", "over_1s"]))
        L.append("1% low = 1000 / mean of the slowest 1% of frame times. Gameplay = presents with at least "
                 f"{GAMEPLAY_DRAWS} draws (menus and loading screens draw a few).\n")
        if p.get("time_split_gameplay"):
            L.append("Where gameplay frame time went (measured counters; may overlap):\n")
            L.append(kvtable(p["time_split_gameplay"]))
        if p.get("frames_by_limit"):
            L.append("Gameplay frames by what dominated them (inferred from the counters): " +
                     ", ".join(f"{k} {v}%" for k, v in p["frames_by_limit"].items()) + "\n")
        stt = p.get("stutters") or {}
        if stt.get("count"):
            L.append(f"**Stutters** (over 2x the previous 30 frames' median and over {STUTTER_MS:.0f} ms): "
                     f"{stt['count']}, {stt.get('per_min_gameplay')} per gameplay minute. By what dominated them: " +
                     ", ".join(f"{k} {v}" for k, v in stt["attributed"].items()) + "\n")
            L.append(table(stt["worst"], ["t", "ms", "typical_ms", "gpu_ms", "cpu_ms", "pace_ms", "move_ms", "pages_up",
                                          "pages_down", "draws", "attributed"]))
    w = p.get("windows")
    if w:
        L.append(f"5 s windows ({w['source']}):\n")
        L.append(kvtable({k: v for k, v in w.items() if k != "source"}))
    if p.get("pacing_bands"):
        L.append("Frame-begin intervals (VICTORY_TIMER_LOG bands):\n")
        L.append(kvtable(p["pacing_bands"]))
    if not p.get("source") and not w:
        L.append("No frame data: the game never presented, or the log has no frame-rate lines.\n")
    b = s["bottleneck"]
    L.append(f"## Bottleneck (inferred)\n\n**{b['class']}**, confidence {b['confidence']}.\n")
    for e in b.get("evidence", []):
        L.append(f"- {e}")
    L.append("")
    co = s.get("stutter_cooccurrence", {})
    if co.get("signals"):
        L.append("## What stutters coincide with\n")
        L.append(f"{co['stutter_seconds']} stutter seconds against {co['gameplay_seconds']} gameplay seconds; {co['note']}.\n")
        L.append(table(co["signals"], ["signal", "in_stutter_seconds_pct", "in_gameplay_seconds_pct", "lift", "stutter_seconds"]))
    L.append("## Memory (measured)\n")
    m = dict(s["memory"])
    res = m.pop("residency", None)
    L.append(kvtable(m))
    L.append("GTT is system RAM the GPU driver holds: it is not in any process's RSS, not in the game's cgroup "
             "(so the launcher's MemoryMax does not cover it) and it cannot be swapped while in use.\n")
    if res:
        L.append("Title memory residency (VIctory's page migration):\n")
        L.append(kvtable(res))
    L.append("## GPU\n")
    L.append(kvtable(s["gpu"]))
    L.append("## CPU\n")
    c = dict(s["cpu"])
    threads = c.pop("threads", None)
    L.append(kvtable(c))
    if threads:
        L.append("Busiest game threads (% of one core; source from the tree the binary was built from):\n")
        L.append(table(threads, ["name", "mean_pct_of_core", "max_pct", "source"]))
    if s["disk"]:
        L.append("## Disk\n")
        L.append(kvtable(s["disk"]))
    oth = s["others"]
    if oth.get("cpu_busiest") or oth.get("rss_biggest_mib"):
        L.append("## Other processes\n")
        if oth.get("cpu_busiest"):
            L.append("Busiest (max % of a core): " + ", ".join(f"{a} {b}" for a, b in oth["cpu_busiest"]) + "\n")
        if oth.get("rss_biggest_mib"):
            L.append("Biggest (max MiB): " + ", ".join(f"{a} {b}" for a, b in oth["rss_biggest_mib"]) + "\n")
    cr = s.get("crash") or {}
    if cr.get("exceptions") or cr.get("errors_first") or cr.get("title_last_output"):
        L.append("## Errors and crash\n")
        for x in cr.get("exceptions", []):
            L.append(f"- {x['t']} {x['kind']} {x['code']} at `{x['at']}` {x.get('what') or ''}")
            for line in x["detail"][:4]:
                L.append(f"    - `{line}`")
        if cr.get("crash_exit"):
            L.append(f"- {cr['crash_exit']}")
        h = cr.get("signature_history")
        if h:
            L.append(f"- signature `{h['signature']}` in {h['earlier_sessions']} earlier session(s)")
        for e in cr.get("errors_first", []):
            L.append(f"- {e['t']} ERROR {e['target']}: {e['msg']}")
        if cr.get("title_last_output"):
            L.append("\nThe title's last output:\n")
            L.append("```\n" + "\n".join(cr["title_last_output"]) + "\n```")
        L.append("")
    if s.get("kernel_events") or s.get("watchdog") or s.get("pressure_episodes"):
        L.append("## Kernel, watchdog, pressure\n")
        for e in s.get("kernel_events", []):
            L.append(f"- {e['t']} {e['src']} [{e['kind']}] {e['msg']}")
        for e in s.get("watchdog", []):
            L.append(f"- {e['t']} {e['ev']} " + ", ".join(f"{k}={v}" for k, v in e.items() if k not in ("t", "ev"))[:300])
        for e in s.get("pressure_episodes", []):
            L.append(f"- {e['t']} level {e['level']}: {', '.join(e['why'] or [])}")
        L.append("")
    if s.get("recovery"):
        rv = s["recovery"]
        L.append("## Recovery\n")
        if rv.get("verdict"):
            L.append(f"{rv['verdict']}.\n")
        be = rv.get("boot_end") or {}
        if be.get("tail"):
            L.append("The boot's last journal lines:\n\n```\n" + "\n".join(be["tail"][-15:]) + "\n```\n")
        if rv.get("last_state"):
            L.append("Last state recorded before the end:\n\n```\n" + json.dumps(rv["last_state"], indent=1) + "\n```\n")
        if rv.get("trend_before_end"):
            L.append("The last two minutes (every 10 s):\n")
            L.append(table(rv["trend_before_end"], ["t", "avail", "swapfree", "gtt", "vram", "psi_mem_full", "swap_in",
                                                    "scope", "lag_ms", "level"]))
    L.append("## Recommendations\n")
    if not s["recommendations"]:
        L.append("None that the data supports.\n")
    for i, rcm in enumerate(s["recommendations"], 1):
        L.append(f"{i}. **[{rcm['kind']}, {rcm['confidence']}]** {rcm['text']}")
        if rcm.get("evidence"):
            L.append(f"   - evidence: {'; '.join(str(e) for e in rcm['evidence'])}")
        if rcm.get("code"):
            L.append(f"   - code: {'; '.join(rcm['code'])}")
    L.append("")
    mo = s["monitor"]
    L.append("## Data quality and monitor cost\n")
    ov = mo.get("overhead") or {}
    if ov:
        L.append(f"- sampler: {ov.get('cpu_pct_one_core')}% of one core ({ov.get('cpu_pct_machine')}% of the machine), "
                 f"{ov.get('max_rss_mib')} MiB peak RSS, {ov.get('samples')} samples, "
                 f"{round((ov.get('bytes_written') or 0) / 1048576, 2)} MiB written, {ov.get('syncs')} syncs (slowest "
                 f"{ov.get('sync_ms_max')} ms); lag p50/p99/max {ov.get('lag_ms_p50')}/{ov.get('lag_ms_p99')}/{ov.get('lag_ms_max')} ms")
    if mo.get("gaps"):
        L.append("- telemetry gaps: " + ", ".join(f"{g['from']} ({g['seconds']} s)" for g in mo["gaps"]))
    ft = mo.get("frame_trace")
    if ft:
        L.append(f"- frame trace: {ft}")
    if mo.get("capabilities_missing"):
        L.append("- not available here: " + ", ".join(f"{k} ({v})" for k, v in mo["capabilities_missing"].items()))
    L.append("")
    L.append(f"Files: `{C.SUMMARY}` (all of the above as data), `{C.TELEMETRY}`, `{C.EVENTS}`, `{C.KERNEL}`, `{C.GAME_LOG}`, "
             f"`{C.FRAMES}`, `{C.META}`.\n")
    return "\n".join(L)


if __name__ == "__main__":
    analyze(C.resolve(sys.argv[1] if len(sys.argv) > 1 else None))
