"""End-to-end test of the monitor without the game: `./run.sh`'s monitor
calls (begin, sampler, end) around a fake game in a real systemd scope.

The fake game logs like VIctory (tracing lines, 5 s stats lines), writes a
frame trace with a few stutters, then reports an unhandled exception and
hangs, as the title's crash handler did for 14 minutes on 2026-12-02. The
watchdog must close it within the grace period, and the report must say so.
"""

import json
import os
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

HERE = Path(__file__).resolve().parent


def fake_game(log_path, frames_path, seconds):
    """Pretend to be VIctory for `seconds`, then crash and hang."""
    log = open(log_path, "a", buffering=1)
    fr = open(frames_path, "ab", buffering=0)
    origin = time.time_ns()
    fr.write(b"VFTRACE1" + struct.pack("<IIQQ", 1, 32, origin, os.getpid()))
    t0 = time.monotonic()

    def iso():
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1e6) % 1000000:06d}Z"

    log.write("build          selftest (00112233445566778899aabbccddeeff)\n")
    log.write(f"{iso()}  INFO victory_gpu::host: host D3D12 device ready\n")
    log.write(f"{iso()}  INFO victory_hle::modules::kernel: the title's arguments args=[]\n")
    log.write(f"{iso()}  INFO victory_gpu::host: presenting to a window width=1280 height=720 format=28\n")
    log.write(f"{iso()}  INFO victory_gpu::um: page residency: 1349 MB of 5956 MB of paged title memory on the card, card room for the title 6128 MB, 10378 MB of the card free; since the start 1152 pages moved up (1152 of them seen by the card, never touched by the CPU), 0 down cold, 0 down for room, 0 down when the processor touched them, 0 taken from the processor to watch, 0 touched while watched or up, 0 not moved by the driver, 0.1 s moving; 0 pages wait for room; pools: 1w:1277/0/0/1277\n")
    n = 0
    last_stats = time.monotonic()
    buf = b""
    last_anchor = 0.0
    while time.monotonic() - t0 < seconds:
        n += 1
        ms = 33.3 if n % 97 else 140.0  # a stutter every 97 frames
        gpu = 20.0 if ms < 100 else 30.0
        time.sleep(ms / 1000)
        t_ns = time.time_ns() - origin
        buf += struct.pack("<QIIIIHHHBB", t_ns, 4000, int(gpu * 1000), 0, 0, 900, 3 if ms > 100 else 0, 0, 1, 0)
        if time.monotonic() - last_anchor > 5:
            buf += struct.pack("<QQ15xB", t_ns, time.time_ns(), 1)
            last_anchor = time.monotonic()
        if len(buf) > 32 * 30:
            fr.write(buf)
            buf = b""
        if time.monotonic() - last_stats >= 5:
            last_stats = time.monotonic()
            log.write(f"{iso()}  INFO stats: clock idle_ms=2.0 busy_percent=93.1 idle_behind_us_ms=0.1 stood_ms=0.0\n")
            log.write(f"{iso()}  INFO stats: frame fps=29.5 frame_ms=33.9 preparing_ms=5.8 copy_ms=3.4 copy_mb=1.0 "
                      f"texture_ms=0.3 texture_mb=0.2 gpu_wait_ms=7.0 draws=900.0 dropped=0.0 indirect=0.0 "
                      f"heap_buffer_passes=0.0 heap_buffer_ms=0.0\n")
            log.write(f"{iso()}  INFO victory_gpu::pipeline: shader translated stage=\"pixel\" hash=0011 user_data=0 samplers=0\n")
    fr.write(buf)
    log.write("VIctory: first-chance exception 0xc0000005 at victory-image-b99f876b74d4a77f.dll+0x2215c35 (write 0x0: nothing mapped there)\n")
    log.write("VIctory: unhandled exception 0xc0000005 at victory-image-b99f876b74d4a77f.dll+0x2215c35 (write 0x0: nothing mapped there)\n")
    log.write("  rax 0x6fffe78c4380 rbx 0x0\n  #0  victory-image-b99f876b74d4a77f.dll+0x2215c35\n")
    log.flush()
    # The title's crash handler: minutes of nothing.
    time.sleep(3600)


def check(cond, what, failures):
    print(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        failures.append(what)


def run(keep=False):
    failures = []
    tmp = Path(tempfile.mkdtemp(prefix="vmon-selftest-", dir=os.environ.get("TMPDIR")))
    os.environ["VMON_DIR"] = str(tmp / "sessions")
    C.SESSIONS = tmp / "sessions"
    exe = tmp / "victory.exe"
    exe.write_bytes(b"MZ fake VICTORY_FRAME_TRACE VICTORY_OUTPUT VICTORY_CRASH_EXIT_S")
    unit = f"um-selftest-{os.getpid()}"
    env = dict(os.environ, MONITOR_CRASH_GRACE_S="3", VICTORY_OUTPUT="1280x720", CONSOLE="series-s",
               VICTORY_NOT_A_KNOB="1", VMON_DIR=str(tmp / "sessions"))
    print(f"selftest in {tmp}")
    r = subprocess.run([sys.executable, str(HERE / "vmon.py"), "begin", "--mode", "play", "--unit", unit, "--exe", str(exe),
                        "--cap", "4096", "--level", "normal"], capture_output=True, text=True, env=env)
    sdir = Path(r.stdout.strip())
    check(r.returncode == 0 and sdir.is_dir(), "begin creates a session and prints its folder", failures)
    if failures:
        print(r.stderr)
        return 1
    check("VICTORY_NOT_A_KNOB" in r.stderr, "begin warns of a knob the binary never reads", failures)
    meta = C.read_json(sdir / C.META)
    check(bool(meta.get("sampler_unit")), "the sampler runs as a user service", failures)
    time.sleep(2)
    t_start = time.time()
    game = subprocess.Popen(["systemd-run", "--user", "--scope", "--collect", "-q", "--unit", unit, "-p", "MemoryMax=512M",
                             "--", sys.executable, str(Path(__file__)), "fakegame", str(sdir / C.GAME_LOG),
                             str(sdir / C.FRAMES), "25"])
    try:
        rc = game.wait(timeout=90)
    except subprocess.TimeoutExpired:
        game.kill()
        rc = -1
    took = time.time() - t_start
    check(rc != -1 and took < 60, f"the watchdog ended the hung game ({took:.0f} s after start, game ran 25 s)", failures)
    r = subprocess.run([sys.executable, str(HERE / "vmon.py"), "end", str(sdir), "--rc", str(rc), "--wait", "60"],
                       capture_output=True, text=True, env=env)
    print("  " + r.stdout.strip().replace("\n", "\n  "))
    ev = C.read_jsonl(sdir / C.EVENTS)
    kinds = [e["ev"] for e in ev]
    check("game_failure" in kinds, "the crash line was seen in the log", failures)
    check("close_requested" in kinds and "close_signal" in kinds, "the watchdog closed the scope", failures)
    check(not (sdir / C.RUNNING).exists(), "the session was finalized", failures)
    s = C.read_json(sdir / C.SUMMARY) or {}
    check(s.get("outcome", {}).get("class") == "crash", f"outcome is a crash ({s.get('outcome', {}).get('text')})", failures)
    check(s.get("outcome", {}).get("signature") == "0xc0000005@victory-image.dll+0x2215c35", "the crash signature is normalized", failures)
    g = (s.get("performance") or {}).get("gameplay") or {}
    check(25 <= (g.get("avg_fps") or 0) <= 31, f"frame trace gives gameplay fps ({g.get('avg_fps')})", failures)
    st = (s.get("performance") or {}).get("stutters") or {}
    check(st.get("count", 0) >= 4, f"stutters found in the trace ({st.get('count')})", failures)
    check((s.get("performance") or {}).get("windows", {}).get("fps_median_gameplay") == 29.5, "5 s stats lines parsed", failures)
    tel = C.read_jsonl(sdir / C.TELEMETRY)
    check(len(tel) >= 20, f"telemetry recorded ({len(tel)} samples)", failures)
    check(any(r.get("g", {}).get("cg") is not None for r in tel), "the game's cgroup was sampled", failures)
    ov = ((s.get("monitor") or {}).get("overhead")) or {}
    check(ov.get("cpu_pct_one_core") is not None, f"overhead measured ({ov.get('cpu_pct_one_core')}% of a core)", failures)
    check((sdir / C.REPORT).exists(), "report.md written", failures)
    # Crash recovery: a session cut short in an earlier boot.
    import recover
    boots = recover.boots()
    prev = [b for b in boots if b["boot_id"] != C.boot_id()]
    if prev:
        b = prev[-1]
        d2 = C.SESSIONS / "20000101-000000-play-recovery-test"
        d2.mkdir(parents=True)
        C.write_json(d2 / C.META, {"id": d2.name, "mode": "play", "created": b["last"] - 300, "boot_id": b["boot_id"],
                                   "monitor": {"level": "normal"}})
        with open(d2 / C.TELEMETRY, "w") as f:
            f.write(json.dumps({"t": b["last"] - 5, "m": {"avail": 300}}) + "\n")
            f.write('{"t": 1, "m": {"av')  # a line cut by the power loss
            f.write("\0" * 64)  # and data that never reached the disk
        (d2 / C.RUNNING).write_text(b["boot_id"])
        done = recover.recover_all(quiet=True)
        rv = C.read_json(d2 / C.RECOVERED) or {}
        check(any(x[0] == d2 for x in done), "an unfinished session from an earlier boot is recovered", failures)
        check("boot_end" in rv, f"the earlier boot's end was read ({rv.get('verdict')})", failures)
        check((rv.get("last_sample") or {}).get("m", {}).get("avail") == 300, "the last good sample survives a torn file", failures)
        check((d2 / C.REPORT).exists(), "the recovered session has a report", failures)
    else:
        print("  skip  recovery: the journal holds no earlier boot")
    print(f"\n{'all passed' if not failures else f'{len(failures)} failed'}")
    if not keep and not failures:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    else:
        print(f"kept: {tmp}")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "fakegame":
        fake_game(sys.argv[2], sys.argv[3], float(sys.argv[4]))
    else:
        sys.exit(run(keep="--keep" in sys.argv))
