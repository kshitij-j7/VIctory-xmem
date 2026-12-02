"""Side by side: what changed between sessions, and what that did.

A difference is called a difference only when the data can carry it: frame
rates are compared with a bootstrap interval over per-second (trace) or
per-window (log) samples, and a warning is raised when the sessions did not
render comparable scenes (draws per frame differ widely) or ended
differently.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import analyze  # noqa: E402
import common as C  # noqa: E402
import frametrace  # noqa: E402

ROWS = [
    ("outcome", lambda s: s["outcome"]["class"]),
    ("duration", lambda s: C.fmt_s(s["duration_s"])),
    ("fps avg (gameplay, trace)", lambda s: (s["performance"].get("gameplay") or {}).get("avg_fps")),
    ("1% low fps (trace)", lambda s: (s["performance"].get("gameplay") or {}).get("low1_fps")),
    ("p99 frame ms (trace)", lambda s: (s["performance"].get("gameplay") or {}).get("p99_ms")),
    ("stutters/min (trace)", lambda s: (s["performance"].get("stutters") or {}).get("per_min_gameplay")),
    ("fps median (5 s windows)", lambda s: (s["performance"].get("windows") or {}).get("fps_median_gameplay")),
    ("fps p10 (5 s windows)", lambda s: (s["performance"].get("windows") or {}).get("fps_p10_gameplay")),
    ("draws/frame (gameplay)", lambda s: (s["performance"].get("windows") or {}).get("draws")),
    ("dropped draws/frame", lambda s: (s["performance"].get("windows") or {}).get("dropped_draws")),
    ("frame ms", lambda s: (s["performance"].get("windows") or {}).get("frame_ms")),
    ("preparing ms", lambda s: (s["performance"].get("windows") or {}).get("preparing_ms")),
    ("copy ms", lambda s: (s["performance"].get("windows") or {}).get("copy_ms")),
    ("GPU wait ms", lambda s: (s["performance"].get("windows") or {}).get("gpu_wait_ms")),
    ("card busy %", lambda s: (s["performance"].get("windows") or {}).get("card_busy_pct")),
    ("GPU activity % (hw)", lambda s: s["gpu"].get("activity_median_pct")),
    ("bottleneck", lambda s: s["bottleneck"]["class"]),
    ("GTT peak MiB", lambda s: s["memory"].get("gtt_max_mib")),
    ("VRAM peak MiB", lambda s: s["memory"].get("vram_max_mib")),
    ("RAM available min MiB", lambda s: s["memory"].get("mem_available_min_mib")),
    ("swap used max MiB", lambda s: s["memory"].get("swap_used_max_mib")),
    ("swap-in total MiB", lambda s: s["memory"].get("swap_in_total_mib")),
    ("memory PSI full max %", lambda s: s["memory"].get("psi_mem_full_max_pct")),
    ("title pages on card MB", lambda s: (s["memory"].get("residency") or {}).get("on_card_mb_last")),
    ("pages up/s", lambda s: (s["memory"].get("residency") or {}).get("pages_up_per_s")),
    ("GPU junction max °C", lambda s: s["gpu"].get("junction_max_c")),
    ("busiest core median %", lambda s: s["cpu"].get("busiest_core_median_pct")),
    ("crash signature", lambda s: s["outcome"].get("signature")),
]


def samples(d, s):
    """Per-second fps from the trace's gameplay presents, else the 5 s
    windows' fps: the samples a difference is tested on."""
    ft = frametrace.read(d / C.FRAMES)
    if ft and ft["frames"]:
        per = {}
        for f in ft["frames"]:
            if f["draws"] >= analyze.GAMEPLAY_DRAWS and f["ms"]:
                per.setdefault(int(f["t"]), []).append(f["ms"])
        vals = [1000 * len(v) / sum(v) for v in per.values() if len(v) >= 3]
        if vals:
            return "per-second fps (trace)", vals
    log = analyze.parse_log(d / C.GAME_LOG)
    ws, _ = analyze.window_stats(log)
    vals = [w["fps"] for w in ws if (w.get("draws") or 0) >= analyze.GAMEPLAY_DRAWS and isinstance(w.get("fps"), float)]
    return "5 s window fps (log)", vals


def compare(refs):
    dirs = [C.resolve(r) for r in refs]
    sums = []
    for d in dirs:
        s = C.read_json(d / C.SUMMARY)
        if not s:
            s = analyze.analyze(d, quiet=True)
        sums.append(s)
    names = [d.name for d in dirs]
    short = [f"S{i + 1}" for i in range(len(dirs))]
    out = ["# Session comparison\n"]
    for sh, n in zip(short, names):
        out.append(f"- **{sh}** `{n}`")
    out.append("")
    # Configuration differences.
    keys = sorted(set().union(*(s.get("config", {}).keys() for s in sums)))
    diff = [k for k in keys if len({str(s.get("config", {}).get(k)) for s in sums}) > 1]
    builds = {s["build"].get("exe_sha256") for s in sums}
    out.append("## What differs\n")
    if diff:
        out.append("| setting | " + " | ".join(short) + " |\n|---|" + "---|" * len(sums))
        for k in diff:
            out.append(f"| {k} | " + " | ".join(str(s.get("config", {}).get(k, "-")) for s in sums) + " |")
        out.append("")
    if len(builds) > 1:
        out.append("Binaries differ: " + ", ".join(f"{sh} {s['build'].get('exe_sha256')} "
                                                   f"({(s['build'].get('source') or {}).get('describe')})" for sh, s in zip(short, sums)) + "\n")
    imported = [sh for sh, d in zip(short, dirs) if (C.read_json(d / C.META) or {}).get("imported")]
    if imported:
        out.append(f"{', '.join(imported)} imported from old logs: their settings are mostly unknown, so a difference in "
                   "settings may not show above.\n")
    elif not diff and len(builds) == 1:
        out.append("Same settings and binary: any difference below is run-to-run variation or a different scene.\n")
    # Metrics.
    out.append("## Results\n")
    out.append("| metric | " + " | ".join(short) + " |\n|---|" + "---|" * len(sums))
    for label, fn in ROWS:
        vals = []
        for s in sums:
            try:
                v = fn(s)
            except (KeyError, TypeError):
                v = None
            vals.append("-" if v is None else str(v))
        if any(v != "-" for v in vals):
            out.append(f"| {label} | " + " | ".join(vals) + " |")
    out.append("")
    # Is the difference real?
    out.append("## Are the frame-rate differences real?\n")
    base_kind, base = samples(dirs[0], sums[0])
    for i in range(1, len(dirs)):
        kind, other = samples(dirs[i], sums[i])
        if kind != base_kind:
            out.append(f"- S1 vs {short[i]}: different sources ({base_kind} / {kind}); compare medians with care.")
        ci = analyze.bootstrap_median_ci(base, other)
        if not ci:
            out.append(f"- S1 vs {short[i]}: too few samples ({len(base)} / {len(other)}) to tell.")
            continue
        d_med = C.median(other) - C.median(base)
        verdict = "inconclusive (the interval spans 0)" if ci[0] <= 0 <= ci[1] else (
            "higher" if d_med > 0 else "lower")
        out.append(f"- S1 vs {short[i]}: median {C.median(base):.1f} → {C.median(other):.1f} fps "
                   f"({d_med:+.1f}; 95% interval {ci[0]:+.1f} to {ci[1]:+.1f}) on {kind}: **{verdict}**.")
    draws = [((s["performance"].get("windows") or {}).get("draws")) for s in sums]
    if all(draws) and max(draws) > 1.25 * min(draws):
        out.append(f"- Warning: draws per frame differ ({', '.join(str(x) for x in draws)}): the sessions rendered different "
                   "scenes, so frame rates are not directly comparable. Compare at the same place in the game.")
    outcomes = {s["outcome"]["class"] for s in sums}
    if len(outcomes) > 1:
        out.append(f"- Sessions ended differently ({', '.join(s['outcome']['class'] for s in sums)}).")
    if len(dirs) == 2:
        out.append("- One session per setting cannot separate a change's effect from run-to-run variation: repeat each "
                   "setting (three short captures at the same place) before trusting small differences.")
    text = "\n".join(out) + "\n"
    print(text)
    return text
