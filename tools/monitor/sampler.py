"""The session sampler: a small process beside the game, outside its cgroup.

Design, for a laptop that can freeze hard under memory pressure:

* Cheap reads only. Kernel files stay open and are re-read with pread at
  offset 0 (no open/close per sample); slow sources (per-thread CPU, other
  processes, DRM fdinfo) are read every few samples, not every one. Nothing
  that walks page tables (smaps) or wakes the GPU is read.
* Every sample is one write(2) of one JSON line, straight to the kernel, so
  nothing sits in a user-space buffer when the machine dies.
* Durability is adaptive: fdatasync every 10 s when the system is calm, every
  2 s when memory or GPU pressure builds, every sample when it is critical.
  The syncs run on a thread of their own, so a slow disk never delays a sample.
* The process locks its memory (mlockall) so that under swap thrash it keeps
  sampling instead of waiting on its own swapped-out pages. Late samples are
  themselves a signal: `lag` (ms behind schedule) rises before a freeze.
* Kernel and EarlyOOM messages come from `journalctl -f` (dmesg is restricted
  here) and go to the session at once, with an immediate sync.
* The watchdog acts on the game's scope only: after a crash the game reports
  (unhandled exception, device removed) it closes the game; it also closes it
  when the system is about to run out of memory, and on a hang (no frames,
  no log output, no CPU for minutes). Every action is logged with its reason.
"""

import ctypes
import json
import os
import re
import resource
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
import probe  # noqa: E402

PAGE = os.sysconf("SC_PAGE_SIZE")
HZ = os.sysconf("SC_CLK_TCK")
NCPU = os.cpu_count() or 1
UID = os.getuid()

# Log lines that mean the game is finished, whatever it does next.
CRASH_PATTERNS = [
    ("crash", re.compile(r"VIctory: unhandled exception (0x[0-9a-fA-F]+) at (\S+)")),
    ("device_removed", re.compile(r"VIctory: host GPU failure|host GPU device removed")),
]
# Log lines worth an event, not an action.
NOTE_PATTERNS = [
    ("first_chance", re.compile(r"VIctory: first-chance exception (0x[0-9a-fA-F]+) at (\S+)")),
    ("panic", re.compile(r"panicked at")),
    ("crash_exit", re.compile(r"VIctory: crash exit")),
]
STATS_FRAME = re.compile(rb"stats: frame fps=([0-9.]+) frame_ms=([0-9.]+).*? draws=([0-9.]+)")
STATS_CLOCK = re.compile(rb"stats: clock .*?busy_percent=([0-9.]+)")

KERNEL_EVENTS = [
    ("oom", re.compile(r"Out of memory|oom-kill|Killed process|oom_reaper|invoked oom-killer")),
    ("gpu_reset", re.compile(r"amdgpu.*(GPU reset|ring \S+ timeout|GPU recovery|reset (begin|succeeded|failed)|soft recovered)", re.I)),
    ("gpu_fault", re.compile(r"amdgpu.*(page fault|PROTECTION_FAULT|VM_L2|GCVM_L2|\[gfxhub\]|\[mmhub\])", re.I)),
    ("gpu_alloc", re.compile(r"(amdgpu|ttm|drm).*(failed to allocate|out of memory|-ENOMEM|-12\b)", re.I)),
    ("hung", re.compile(r"blocked for more than|hung_task|soft lockup|hard LOCKUP|rcu.*stall", re.I)),
    ("io_error", re.compile(r"nvme.*(timeout|reset|error)|I/O error|EXT4-fs error|Buffer I/O", re.I)),
    ("thermal", re.compile(r"thermal|throttl|critical temperature", re.I)),
    ("earlyoom_kill", re.compile(r"sending SIG(TERM|KILL)|killing process|escalating to SIGKILL", re.I)),
]


class Src:
    """A kernel file kept open and re-read from offset 0."""

    __slots__ = ("path", "fd", "why")

    def __init__(self, path):
        self.path = str(path)
        self.why = "ok"
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        except OSError as e:
            self.fd = None
            self.why = e.strerror

    def read(self, n=65536):
        if self.fd is None:
            return None
        try:
            return os.pread(self.fd, n, 0)
        except OSError as e:
            self.why = e.strerror
            return None

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def ints_kv(b, wanted=None):
    """`key value` (or `key: value kB`) lines into ints."""
    out = {}
    if not b:
        return out
    for line in b.split(b"\n"):
        p = line.split()
        if len(p) >= 2:
            k = p[0].rstrip(b":").decode()
            if wanted is None or k in wanted:
                try:
                    out[k] = int(p[1])
                except ValueError:
                    pass
    return out


def psi_totals(b):
    """(some_total_us, full_total_us, some_avg10) of a pressure file."""
    some = full = 0
    avg10 = 0.0
    if not b:
        return None
    for line in b.split(b"\n"):
        if line.startswith(b"some"):
            parts = line.split()
            avg10 = float(parts[1].split(b"=")[1])
            some = int(parts[4].split(b"=")[1])
        elif line.startswith(b"full"):
            full = int(line.split()[4].split(b"=")[1])
    return some, full, avg10


def proc_stat_fields(b):
    """Fields of /proc/<pid>/stat after the comm (which may hold spaces)."""
    r = b.rfind(b")")
    return b[b.find(b"(") + 1:r].decode(errors="replace"), b[r + 2:].split()


class Sampler:
    def __init__(self, sdir, unit, level="normal", interval=None):
        self.dir = Path(sdir)
        self.meta = C.read_json(self.dir / C.META, {})
        self.unit = unit or self.meta.get("unit")
        self.level_name = level
        self.deep = level == "deep"
        self.interval = interval or (0.5 if self.deep else 1.0)
        cfg = self.meta.get("monitor", {})
        self.guard = str(cfg.get("guard", "1")) != "0"
        self.hang_s = float(cfg.get("hang_kill_s", 180))
        self.crash_grace = float(cfg.get("crash_grace_s", 15))
        self.started = time.time()
        self.boot = C.boot_id()

        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC
        self.tel = os.open(self.dir / C.TELEMETRY, flags, 0o644)
        self.ev = os.open(self.dir / C.EVENTS, flags, 0o644)
        self.kern = os.open(self.dir / C.KERNEL, flags, 0o644)
        self.bytes_written = 0
        self.ev_lock = threading.Lock()

        # Durability: a thread that syncs every file the session holds.
        self.sync_now = threading.Event()
        self.sync_count = 0
        self.sync_ms_max = 0.0
        self.last_sync = time.monotonic()
        self.stop = threading.Event()

        # System sources.
        self.f_mem = Src("/proc/meminfo")
        self.f_vm = Src("/proc/vmstat")
        self.f_stat = Src("/proc/stat")
        self.f_psi = {r: Src(f"/proc/pressure/{r}") for r in ("memory", "io", "cpu")}
        self.f_disk = Src("/proc/diskstats")
        self.disk = probe.nvme_disk(C.ROOT) or "nvme0n1"
        self.gpu = probe.dgpu(os.environ.get("DRI_PRIME") or self.meta.get("env", {}).get("DRI_PRIME"))
        g = self.gpu["sys"] if self.gpu else None
        self.f_gpu = {}
        if g:
            for k, f in [("vram", "mem_info_vram_used"), ("vis", "mem_info_vis_vram_used"),
                         ("gtt", "mem_info_gtt_used"), ("metrics", "gpu_metrics"),
                         ("busy", "gpu_busy_percent"), ("rt", "power/runtime_status")]:
                self.f_gpu[k] = Src(f"{g}/{f}")
        self.gtt_total = (self.gpu or {}).get("gtt_mib") or 0
        self.vram_total = (self.gpu or {}).get("vram_mib") or 0
        self.render_node = (self.gpu or {}).get("render")
        self.render_rdev = None
        if self.render_node:
            try:
                self.render_rdev = os.stat(self.render_node).st_rdev
            except OSError:
                pass
        kt = probe.k10temp()
        self.f_tctl = Src(kt + "/temp1_input") if kt else None
        self.f_freq = [Src(f"/sys/devices/system/cpu/cpu{i}/cpufreq/cpuinfo_avg_freq") for i in range(NCPU)]
        if self.f_freq and self.f_freq[0].fd is None:
            self.f_freq = [Src(f"/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq") for i in range(NCPU)]

        mi = ints_kv(self.f_mem.read())
        self.mem_total = mi.get("MemTotal", 1) >> 10
        self.swap_total = mi.get("SwapTotal", 0) >> 10

        # Game scope.
        self.scope_dir = None
        self.scope_seen = False
        self.scope_src = {}
        self.game_pid = None
        self.game_srcs = {}
        self.drm_fdinfo = []
        self.drm_scan_at = 0.0
        self.threads_prev = {}
        self.sys_prev = {}

        # Log tail.
        self.log_path = self.dir / C.GAME_LOG
        self.log_fd = None
        self.log_pos = 0
        self.log_rest = b""
        self.last_log_growth = time.monotonic()
        self.frames_path = self.dir / C.FRAMES
        self.frames_size = 0
        self.frames_fd = None
        self.last_frame_line = None
        self.last_present = None
        self.presents_total = 0
        self.live_fps = None
        self.live_draws = None
        self.live_busy = None
        self.stats_frames_seen = 0

        # State.
        self.prev = {}
        self.lvl = 0
        self.lvl_since = time.monotonic()
        self.calm_since = time.monotonic()
        self.critical_run = 0
        self.kernel_alarm_at = 0.0
        self.foreign_oom = None
        self.snap_at = {}
        self.closing = None
        self.crash_seen = None
        self.n = 0
        self.errors = {}
        self.lags = []
        self.journal = None
        self.game_cpu_prev = None
        self.low_cpu_since = None

    # --- output -----------------------------------------------------------

    def write(self, fd, obj):
        line = (json.dumps(obj, separators=(",", ":"), default=str) + "\n").encode()
        os.write(fd, line)
        self.bytes_written += len(line)

    def event(self, ev_name, **kw):
        rec = {"t": round(time.time(), 3), "ev": ev_name, **kw}
        with self.ev_lock:
            self.write(self.ev, rec)
        return rec

    def syncer(self):
        """fdatasync everything the session holds when asked."""
        while not self.stop.is_set():
            self.sync_now.wait(1.0)
            if not self.sync_now.is_set():
                continue
            self.sync_now.clear()
            t0 = time.monotonic()
            for fd in (self.tel, self.ev, self.kern):
                try:
                    os.fdatasync(fd)
                except OSError:
                    pass
            # The game's own outputs: a read-only descriptor is enough to
            # make the kernel write a file's dirty pages.
            for p in (self.log_path, self.frames_path):
                try:
                    fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC)
                    try:
                        os.fdatasync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    pass
            ms = (time.monotonic() - t0) * 1000
            self.sync_count += 1
            self.sync_ms_max = max(self.sync_ms_max, ms)
            if ms > 500:
                self.event("slow_sync", ms=round(ms))

    # --- kernel log ---------------------------------------------------------

    def journal_reader(self):
        cmd = ["journalctl", "-f", "-n", "0", "-o", "json", "--output-fields=MESSAGE,PRIORITY,SYSLOG_IDENTIFIER",
               "_TRANSPORT=kernel", "+", "SYSLOG_IDENTIFIER=earlyoom"]
        try:
            self.journal = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as e:
            self.event("journal_unavailable", why=str(e))
            return
        lines_this_second = 0
        second = int(time.time())
        for raw in self.journal.stdout:
            if self.stop.is_set():
                break
            try:
                j = json.loads(raw)
            except ValueError:
                continue
            msg = j.get("MESSAGE")
            if isinstance(msg, list):  # binary messages come as byte lists
                msg = bytes(msg).decode(errors="replace")
            if not isinstance(msg, str):
                continue
            t = int(j.get("__REALTIME_TIMESTAMP", time.time() * 1e6)) / 1e6
            src = "earlyoom" if j.get("SYSLOG_IDENTIFIER") == "earlyoom" else "kernel"
            now_s = int(time.time())
            if now_s != second:
                second, lines_this_second = now_s, 0
            lines_this_second += 1
            if lines_this_second > 400:  # a storm: keep the start of it
                continue
            rec = {"t": round(t, 6), "src": src, "pri": int(j.get("PRIORITY", 6)), "msg": msg}
            with self.ev_lock:
                self.write(self.kern, rec)
            for kind, rx in KERNEL_EVENTS:
                if kind == "earlyoom_kill" and src != "earlyoom":
                    continue
                if kind == "thermal" and src != "kernel":
                    continue
                if rx.search(msg):
                    self.event("kernel", kind=kind, src=src, msg=msg[:300])
                    # The kernel's own OOM killer taking a process outside
                    # the game: the system is already collapsing (on
                    # 2026-12-02 it took 5 minutes and dbus and systemd
                    # before the game, whose GPU memory its score ignores).
                    m = re.search(r"Out of memory: Killed process (\d+)", msg) if src == "kernel" else None
                    if m and int(m[1]) not in set(self.scope_pids()):
                        self.foreign_oom = msg[:200]
                    if kind != "thermal":
                        self.kernel_alarm_at = time.monotonic()
                        self.sync_now.set()
                    break

    # --- game scope -----------------------------------------------------------

    def find_scope(self):
        if not self.unit:
            return None
        base = Path(f"/sys/fs/cgroup/user.slice/user-{UID}.slice/user@{UID}.service")
        for cand in (base / "app.slice" / f"{self.unit}.scope", base / f"{self.unit}.scope"):
            if cand.is_dir():
                return cand
        hits = list(base.glob(f"**/{self.unit}.scope"))
        return hits[0] if hits else None

    def open_scope(self, d):
        self.scope_dir = d
        self.scope_src = {k: Src(d / f) for k, f in [
            ("cur", "memory.current"), ("swap", "memory.swap.current"), ("events", "memory.events"),
            ("psi", "memory.pressure"), ("cpu", "cpu.stat"), ("procs", "cgroup.procs"), ("stat", "memory.stat"),
            ("peak", "memory.peak"), ("max", "memory.max")]}
        self.event("scope_found", path=str(d))

    def scope_pids(self):
        b = self.scope_src.get("procs") and self.scope_src["procs"].read()
        if not b:
            return []
        return [int(x) for x in b.split()]

    def pick_game(self, pids):
        """The scope's biggest process by resident memory: the title's."""
        best, best_rss = None, -1
        for pid in pids:
            try:
                with open(f"/proc/{pid}/statm", "rb") as f:
                    rss = int(f.read().split()[1])
            except (OSError, ValueError, IndexError):
                continue
            if rss > best_rss:
                best, best_rss = pid, rss
        if best != self.game_pid:
            for s in self.game_srcs.values():
                s.close()
            self.game_pid = best
            self.game_srcs = {}
            self.threads_prev = {}
            self.drm_fdinfo = []
            self.drm_scan_at = 0
            if best:
                self.game_srcs = {"stat": Src(f"/proc/{best}/stat"), "status": Src(f"/proc/{best}/status")}
                try:
                    comm = Path(f"/proc/{best}/comm").read_text().strip()
                    cmd = Path(f"/proc/{best}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")[:300]
                except OSError:
                    comm, cmd = "?", ""
                self.event("game_process", pid=best, comm=comm, cmdline=cmd)

    def scan_drm(self):
        """The game's descriptors on the card's render node (each is a DRM
        client with its own memory and engine-time counters in fdinfo)."""
        out = []
        if not self.game_pid or self.render_rdev is None:
            return out
        fdd = f"/proc/{self.game_pid}/fd"
        try:
            fds = os.listdir(fdd)
        except OSError:
            return out
        for fd in fds:
            try:
                st = os.stat(f"{fdd}/{fd}")
            except OSError:
                continue
            if st.st_rdev == self.render_rdev and (st.st_mode & 0o170000) == 0o020000:
                out.append(Src(f"/proc/{self.game_pid}/fdinfo/{fd}"))
        return out

    def read_drm(self, dt):
        clients = {}
        for s in self.drm_fdinfo:
            b = s.read(8192)
            if not b:
                continue
            d = {}
            for line in b.decode(errors="replace").splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                d[k.strip()] = v.strip()
            cid = d.get("drm-client-id")
            if cid:
                clients[cid] = d
        if not clients:
            return None
        def kib(v):
            p = v.split()
            n = float(p[0])
            unit = p[1] if len(p) > 1 else ""
            return n / 1024 if unit == "KiB" else n if unit == "MiB" else n / 1048576
        mem = {}
        eng = {}
        for d in clients.values():
            for k, v in d.items():
                if k.startswith("drm-memory-") or k.startswith("drm-resident-"):
                    name = k.split("-", 2)[2]
                    key = ("res_" if k.startswith("drm-resident-") else "") + name
                    mem[key] = mem.get(key, 0) + kib(v)
                elif k.startswith("drm-engine-") and not k.startswith("drm-engine-capacity"):
                    eng[k[11:]] = eng.get(k[11:], 0) + int(v.split()[0])
        out = {k: round(v) for k, v in mem.items() if k in ("vram", "gtt", "cpu", "res_vram", "res_gtt")}
        prev = self.prev.get("drm_eng")
        if prev and dt > 0:
            for k, ns in eng.items():
                if k in prev and k in ("gfx", "compute", "dma"):
                    out[k] = round(100.0 * (ns - prev[k]) / (dt * 1e9), 1)
        self.prev["drm_eng"] = eng
        out["clients"] = len(clients)
        return out

    def threads(self, dt):
        """The game process's busiest threads (% of one core)."""
        if not self.game_pid:
            return None
        task = f"/proc/{self.game_pid}/task"
        try:
            tids = os.listdir(task)
        except OSError:
            return None
        now = {}
        for tid in tids:
            try:
                with open(f"{task}/{tid}/stat", "rb") as f:
                    comm, fields = proc_stat_fields(f.read())
                now[tid] = (comm, int(fields[11]) + int(fields[12]))
            except (OSError, ValueError, IndexError):
                continue
        rows = {}
        for tid, (comm, ticks) in now.items():
            if tid in self.threads_prev:
                d = ticks - self.threads_prev[tid][1]
                if d > 0:
                    # Same-named threads (pools) are summed, and their count kept.
                    r = rows.setdefault(comm, [0.0, 0])
                    r[0] += 100.0 * d / HZ / dt
                    r[1] += 1
        self.threads_prev = now
        top = sorted(rows.items(), key=lambda kv: -kv[1][0])[: (14 if self.deep else 8)]
        return {"n": len(now), "top": [[c, round(v[0], 1), v[1]] for c, v in top if v[0] >= 0.5]}

    def system_top(self, dt):
        """Busiest and biggest processes outside the game's scope."""
        pids_game = set(self.scope_pids()) if self.scope_dir else set()
        cur = {}
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) in pids_game:
                continue
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    comm, fields = proc_stat_fields(f.read())
                cur[pid] = (comm, int(fields[11]) + int(fields[12]), int(fields[21]) * PAGE >> 20)
            except (OSError, ValueError, IndexError):
                continue
        cpu = []
        for pid, (comm, ticks, rss) in cur.items():
            p = self.sys_prev.get(pid)
            if p and dt > 0:
                v = 100.0 * (ticks - p[1]) / HZ / dt
                if v >= 1.0:
                    cpu.append([comm, int(pid), round(v, 1)])
        self.sys_prev = cur
        cpu.sort(key=lambda r: -r[2])
        rss = sorted(([c, int(p), r] for p, (c, _, r) in cur.items()), key=lambda r: -r[2])[:6]
        return {"cpu": cpu[:6], "rss": rss}

    # --- the game's log and frames ---------------------------------------------

    def tail_log(self):
        if self.log_fd is None:
            try:
                self.log_fd = os.open(self.log_path, os.O_RDONLY | os.O_CLOEXEC)
            except OSError:
                return 0, []
        try:
            chunk = os.pread(self.log_fd, 1 << 20, self.log_pos)
        except OSError:
            return 0, []
        if not chunk:
            return 0, []
        self.log_pos += len(chunk)
        self.last_log_growth = time.monotonic()
        data = self.log_rest + chunk
        lines = data.split(b"\n")
        self.log_rest = lines.pop()
        if len(self.log_rest) > 65536:
            self.log_rest = b""
        hits = []
        for line in lines:
            if b"stats: " in line:
                m = STATS_FRAME.search(line)
                if m:
                    self.live_fps = float(m[1])
                    self.live_draws = float(m[3])
                    self.stats_frames_seen += 1
                    continue
                m = STATS_CLOCK.search(line)
                if m:
                    self.live_busy = float(m[1])
                continue
            if b"VIctory:" in line or b"panicked" in line:
                text = C.strip_ansi(line.decode(errors="replace"))
                for kind, rx in CRASH_PATTERNS:
                    m = rx.search(text)
                    if m:
                        hits.append((kind, text[:400]))
                        break
                else:
                    for kind, rx in NOTE_PATTERNS:
                        if rx.search(text):
                            self.event("log", kind=kind, line=text[:400])
                            break
        return len(chunk), hits

    def frames(self):
        """Presents since the last sample: the frame trace's new records of
        kind 0 (its writer also adds an anchor every 5 s, hung game or not,
        so growth alone would hide a hang)."""
        if self.frames_fd is None:
            try:
                self.frames_fd = os.open(self.frames_path, os.O_RDONLY | os.O_CLOEXEC)
            except OSError:
                return None
            self.frames_size = 32  # past the header
        try:
            size = os.fstat(self.frames_fd).st_size
        except OSError:
            return None
        whole = self.frames_size + (size - self.frames_size) // 32 * 32
        if whole <= self.frames_size:
            return 0
        try:
            chunk = os.pread(self.frames_fd, whole - self.frames_size, self.frames_size)
        except OSError:
            return None
        self.frames_size += len(chunk) // 32 * 32
        new = sum(1 for i in range(31, len(chunk), 32) if chunk[i] == 0)
        if new:
            self.presents_total += new
            self.last_present = time.monotonic()
        return new

    # --- one sample ---------------------------------------------------------------

    def sample(self, now, dt):
        p = self.prev
        rec = {"t": round(time.time(), 3)}
        # Each part on its own: one failing read must not cost the others
        # (above all not the log tail the watchdog lives on).
        hits = []
        for part in (self._system, self._scope, self._systop, self._output):
            try:
                got = part(rec, now, dt)
                if got:
                    hits = got
            except Exception as e:
                key = part.__name__
                if self.errors.get(key, 0) < 3:
                    self.event("sample_error", part=key, error=repr(e)[:300])
                self.errors[key] = self.errors.get(key, 0) + 1
        return rec, hits

    def _system(self, rec, now, dt):
        p = self.prev
        # Memory.
        mi = ints_kv(self.f_mem.read())
        m = {k: mi.get(src, 0) >> 10 for k, src in [
            ("avail", "MemAvailable"), ("free", "MemFree"), ("swapfree", "SwapFree"), ("shmem", "Shmem"),
            ("anon", "AnonPages"), ("cached", "Cached"), ("dirty", "Dirty"), ("wb", "Writeback"),
            ("swapcached", "SwapCached"), ("sunrec", "SUnreclaim")]}
        rec["m"] = m
        vm = ints_kv(self.f_vm.read())
        if "vm" in p and dt > 0:
            pv = p["vm"]
            def rate(k):
                return (vm.get(k, 0) - pv.get(k, 0)) / dt
            stall = sum(vm.get(k, 0) - pv.get(k, 0) for k in vm if k.startswith("allocstall"))
            rec["vm"] = {
                "sin": round(rate("pswpin") * PAGE / 1048576, 2),
                "sout": round(rate("pswpout") * PAGE / 1048576, 2),
                "majf": round(rate("pgmajfault")),
                "pgf": round(rate("pgfault")),
                "scan_d": round(rate("pgscan_direct")),
                "scan_k": round(rate("pgscan_kswapd")),
                "steal": round(rate("pgsteal_direct") + rate("pgsteal_kswapd")),
                "stall": round(stall / dt, 1),
                "ref_a": round(rate("workingset_refault_anon")),
                "ref_f": round(rate("workingset_refault_file")),
                "cstall": round(rate("compact_stall"), 1),
            }
            if vm.get("oom_kill", 0) != pv.get("oom_kill", 0):
                rec["vm"]["oom_kill"] = vm.get("oom_kill", 0) - pv.get("oom_kill", 0)
                self.event("oom_kill_counter", n=rec["vm"]["oom_kill"])
                self.kernel_alarm_at = time.monotonic()
        p["vm"] = vm
        # Pressure: the share of the interval stalled, from the µs totals.
        psi = {}
        for r, s in self.f_psi.items():
            v = psi_totals(s.read())
            if v is None:
                continue
            key = "psi_" + r
            if key in p and dt > 0:
                psi[r[0] + "s"] = round((v[0] - p[key][0]) / (dt * 1e4), 1)
                if r != "cpu":
                    psi[r[0] + "f"] = round((v[1] - p[key][1]) / (dt * 1e4), 1)
            p[key] = v
        psi["m10"] = p["psi_memory"][2] if "psi_memory" in p else None
        rec["psi"] = psi
        # CPU.
        st = self.f_stat.read()
        if st:
            cpus = []
            for line in st.split(b"\n"):
                if not line.startswith(b"cpu"):
                    break
                f = [int(x) for x in line.split()[1:9]]
                idle = f[3] + f[4]
                cpus.append((sum(f), idle, f[4]))
            if "cpu" in p:
                def util(a, b):
                    tot = a[0] - b[0]
                    return 100.0 * (tot - (a[1] - b[1])) / tot if tot > 0 else 0.0
                c0, p0 = cpus[0], p["cpu"][0]
                tot = c0[0] - p0[0]
                rec["cpu"] = {
                    "u": round(util(c0, p0), 1),
                    "io": round(100.0 * (c0[2] - p0[2]) / tot, 1) if tot > 0 else 0.0,
                    "c": [round(util(a, b)) for a, b in zip(cpus[1:], p["cpu"][1:])],
                }
            p["cpu"] = cpus
        if self.n % 2 == 0 or self.deep:
            freqs = []
            for s in self.f_freq:
                b = s.read(64)
                freqs.append(int(b) // 1000 if b and b.strip().isdigit() else None)
            if any(freqs):
                rec.setdefault("cpu", {})["f"] = freqs
            if self.f_tctl:
                b = self.f_tctl.read(64)
                if b:
                    rec.setdefault("cpu", {})["tc"] = int(b) // 1000
        # GPU.
        if self.f_gpu:
            gpu = {}
            for k in ("vram", "vis", "gtt"):
                b = self.f_gpu[k].read(64)
                if b:
                    gpu[k] = int(b) >> 20
            mb = self.f_gpu["metrics"].read(4096)
            gm = probe.gpu_metrics(mb) if mb else None
            if gm:
                gpu.update({k: v for k, v in gm.items() if v is not None})
            else:
                b = self.f_gpu["busy"].read(16)
                if b:
                    gpu["act"] = int(b)
                else:
                    rt = self.f_gpu["rt"].read(32)
                    if rt and rt.strip() == b"suspended":
                        gpu["asleep"] = 1
            rec["gpu"] = gpu
        # Disk the session (and swap) lives on.
        ds = self.f_disk.read()
        if ds:
            for line in ds.split(b"\n"):
                f = line.split()
                if len(f) > 13 and f[2].decode() == self.disk:
                    vals = [int(x) for x in f[3:14]]
                    if "disk" in p and dt > 0:
                        d = [a - b for a, b in zip(vals, p["disk"])]
                        ios = d[0] + d[4]
                        rec["dsk"] = {
                            "r": round(d[2] * 512 / 1048576 / dt, 2),
                            "w": round(d[6] * 512 / 1048576 / dt, 2),
                            "util": round(min(100.0, d[9] / (dt * 10)), 1),
                            "aw": round((d[3] + d[7]) / ios, 2) if ios else 0.0,
                        }
                    p["disk"] = vals
                    break

    def _scope(self, rec, now, dt):
        p = self.prev
        # Game scope.
        if self.scope_dir is None and self.n % 2 == 0:
            d = self.find_scope()
            if d:
                self.open_scope(d)
                self.scope_seen = True
        if self.scope_dir is not None:
            g = {}
            b = self.scope_src["cur"].read(64)
            if b is None and not self.scope_dir.exists():
                self.event("scope_gone")
                self.scope_dir = None
                for s in self.scope_src.values():
                    s.close()
                self.scope_src = {}
            else:
                if b:
                    g["cg"] = int(b) >> 20
                b = self.scope_src["swap"].read(64)
                if b:
                    g["cgsw"] = int(b) >> 20
                evs = ints_kv(self.scope_src["events"].read(1024))
                interesting = {k: v for k, v in evs.items() if v and k in ("oom", "oom_kill", "max", "high", "oom_group_kill")}
                if interesting:
                    g["ev"] = interesting
                    if interesting != p.get("cg_ev"):
                        self.event("cgroup_memory_events", **interesting)
                    p["cg_ev"] = interesting
                v = psi_totals(self.scope_src["psi"].read(512))
                if v and "cgpsi" in p and dt > 0:
                    g["mps"] = round((v[0] - p["cgpsi"][0]) / (dt * 1e4), 1)
                    g["mpf"] = round((v[1] - p["cgpsi"][1]) / (dt * 1e4), 1)
                if v:
                    p["cgpsi"] = v
                cs = ints_kv(self.scope_src["cpu"].read(1024), {"usage_usec"})
                if "usage_usec" in cs:
                    if "cgcpu" in p and dt > 0:
                        g["cpu"] = round((cs["usage_usec"] - p["cgcpu"]) / (dt * 1e4), 1)
                    p["cgcpu"] = cs["usage_usec"]
                if self.n % 10 == 0 or self.game_pid is None:
                    pids = self.scope_pids()
                    g["procs"] = len(pids)
                    self.pick_game(pids)
                if self.n % 10 == 0:
                    ms = ints_kv(self.scope_src["stat"].read(), {"anon", "file", "shmem", "kernel", "pagetables", "sock", "file_mapped"})
                    g["stat"] = {k: v >> 20 for k, v in ms.items()}
                if self.game_pid and (self.n % 2 == 0 or self.deep):
                    sb = self.game_srcs["stat"].read(2048)
                    if sb:
                        _, f = proc_stat_fields(sb)
                        majf = int(f[9])
                        if "gmajf" in p and dt > 0:
                            g["majf"] = round((majf - p["gmajf"][0]) / (now - p["gmajf"][1]))
                        p["gmajf"] = (majf, now)
                        g["thr"] = int(f[17])
                    ss = ints_kv(self.game_srcs["status"].read(4096), {"VmRSS", "RssAnon", "RssFile", "RssShmem", "VmSwap"})
                    if ss:
                        g.update({"rss": ss.get("VmRSS", 0) >> 10, "anon": ss.get("RssAnon", 0) >> 10,
                                  "shm": ss.get("RssShmem", 0) >> 10, "swap": ss.get("VmSwap", 0) >> 10})
                    elif not os.path.exists(f"/proc/{self.game_pid}"):
                        self.game_pid = None
                if self.game_pid:
                    if now - self.drm_scan_at > 30:
                        for s in self.drm_fdinfo:
                            s.close()
                        self.drm_fdinfo = self.scan_drm()
                        self.drm_scan_at = now
                    if self.n % 2 == 0 or self.deep:
                        d = self.read_drm(now - p.get("drm_t", now))
                        p["drm_t"] = now
                        if d:
                            rec["drm"] = d
                    if self.n % (2 if self.deep else 5) == 0:
                        t = self.threads(now - p.get("thr_t", now) or 1)
                        p["thr_t"] = now
                        if t and t["top"]:
                            rec["thr"] = t
                rec["g"] = g

    def _systop(self, rec, now, dt):
        p = self.prev
        if self.n % 15 == 0:
            rec["sys"] = self.system_top(now - p.get("sys_t", now) or 1)
            p["sys_t"] = now

    def _output(self, rec, now, dt):
        # The game's output.
        nbytes, hits = self.tail_log()
        pres = self.frames()
        lg = {"b": nbytes}
        if pres is not None:
            lg["pres"] = pres
        if self.live_fps is not None:
            lg["fps"] = self.live_fps
            lg["draws"] = self.live_draws
            self.live_fps = None
        if self.live_busy is not None:
            lg["busy"] = self.live_busy
            self.live_busy = None
        rec["log"] = lg
        return hits

    # --- pressure levels and the watchdog -----------------------------------------------

    def assess(self, rec, lag_ms, now):
        m, psi, gpu, vm = rec.get("m", {}), rec.get("psi", {}), rec.get("gpu", {}), rec.get("vm", {})
        avail = m.get("avail", self.mem_total)
        swapfree = m.get("swapfree", self.swap_total)
        gtt = gpu.get("gtt", 0)
        reasons = []
        crit = []
        if avail < 0.05 * self.mem_total:
            crit.append(f"MemAvailable {avail} MiB")
        elif avail < 0.15 * self.mem_total:
            reasons.append(f"MemAvailable {avail} MiB")
        if self.swap_total and swapfree < 0.05 * self.swap_total:
            crit.append(f"swap free {swapfree} MiB")
        if (psi.get("mf") or 0) >= 20:
            crit.append(f"memory PSI full {psi['mf']}%")
        elif (psi.get("ms") or 0) >= 10:
            reasons.append(f"memory PSI some {psi['ms']}%")
        if self.gtt_total and gtt >= 0.97 * self.gtt_total:
            crit.append(f"GTT {gtt}/{self.gtt_total} MiB")
        elif self.gtt_total and gtt >= 0.90 * self.gtt_total:
            reasons.append(f"GTT {gtt}/{self.gtt_total} MiB")
        if self.vram_total and gpu.get("vram", 0) >= 0.97 * self.vram_total:
            reasons.append(f"VRAM {gpu['vram']}/{self.vram_total} MiB")
        if (vm.get("sin") or 0) >= 20:
            reasons.append(f"swap-in {vm['sin']} MiB/s")
        if lag_ms >= 1000:
            crit.append(f"sampler {lag_ms:.0f} ms late")
        elif lag_ms >= 250:
            reasons.append(f"sampler {lag_ms:.0f} ms late")
        if now - self.kernel_alarm_at < 10:
            crit.append("kernel memory/GPU event")
        new = 2 if crit else 1 if reasons else 0
        if new >= self.lvl:
            if new > self.lvl:
                self.event("level", level=["normal", "elevated", "critical"][new], why=crit + reasons)
                self.snapshot(["normal", "elevated", "critical"][new], crit + reasons)
            self.lvl = new
            self.calm_since = now
        elif now - self.calm_since >= 15:
            self.event("level", level=["normal", "elevated", "critical"][new], why=["calm for 15 s"])
            self.lvl = new
            self.calm_since = now
        self.critical_run = self.critical_run + 1 if crit else 0
        return crit

    def snapshot(self, reason, why):
        """Full detail once per episode: everything the per-second line
        leaves out. Rate-limited per reason."""
        now = time.monotonic()
        if now - self.snap_at.get(reason, -1e9) < (15 if reason == "critical" else 60):
            return
        self.snap_at[reason] = now
        snap = {
            "t": round(time.time(), 3), "reason": reason, "why": why,
            "meminfo_kib": probe.meminfo(),
            "vmstat": ints_kv(self.f_vm.read()),
            "psi": {r: probe.psi(r) for r in ("memory", "io", "cpu")},
            "buddyinfo": (probe.read("/proc/buddyinfo") or "").strip().splitlines(),
            "top_rss": probe.top_processes(12),
            "gpu": probe.gpu_state(self.gpu),
        }
        if self.scope_dir is not None:
            snap["scope_memory_stat"] = ints_kv(self.scope_src["stat"].read())
            snap["scope_memory_events"] = ints_kv(self.scope_src["events"].read(1024))
        if self.game_pid:
            snap["game_status"] = probe.read(f"/proc/{self.game_pid}/status")
            snap["game_threads"] = self.threads(1.0)
            snap["game_oom_score"] = (probe.read(f"/proc/{self.game_pid}/oom_score") or "").strip()
        d = self.dir / C.SNAPSHOTS
        d.mkdir(exist_ok=True)
        name = f"{time.strftime('%H%M%S')}-{reason}.json"
        try:
            with open(d / name, "w") as f:
                json.dump(snap, f, separators=(",", ":"), default=str)
        except OSError:
            return
        self.event("snapshot", file=f"{C.SNAPSHOTS}/{name}", reason=reason)
        self.sync_now.set()

    def kill_scope(self, signal_no):
        if self.scope_dir is None:
            return False
        if signal_no == signal.SIGKILL:
            try:
                (self.scope_dir / "cgroup.kill").write_text("1")
                return True
            except OSError:
                pass
        for pid in self.scope_pids():
            try:
                os.kill(pid, signal_no)
            except OSError:
                pass
        return True

    def close_game(self, reason, detail, grace, hard=False):
        """Close the game's scope on a thread of its own: the grace lets the
        game end itself first (its crash exit, its own logs)."""
        if self.closing:
            return
        self.closing = {"reason": reason, "at": time.time()}
        self.event("close_requested", reason=reason, detail=detail, grace_s=grace, hard=hard)
        self.snapshot("close-" + reason, [detail])
        self.sync_now.set()

        def run():
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                if self.scope_dir is None or not self.scope_dir.exists():
                    self.event("closed_itself", reason=reason, after_s=round(time.monotonic() - deadline + grace, 1))
                    return
                time.sleep(0.25)
            if not hard:
                self.kill_scope(signal.SIGTERM)
                self.event("close_signal", reason=reason, signal="SIGTERM")
                t_end = time.monotonic() + 4
                while time.monotonic() < t_end:
                    if self.scope_dir is None or not self.scope_dir.exists():
                        self.event("closed", reason=reason, by="SIGTERM")
                        return
                    time.sleep(0.25)
            ok = self.kill_scope(signal.SIGKILL)
            self.event("close_signal", reason=reason, signal="SIGKILL", sent=ok)
            self.sync_now.set()

        threading.Thread(target=run, name="close", daemon=True).start()

    def watchdog(self, rec, crit, hits, now):
        if self.scope_dir is None:
            return
        for kind, line in hits:
            self.event("game_failure", kind=kind, line=line)
            if not self.crash_seen:
                self.crash_seen = {"kind": kind, "line": line, "t": time.time()}
            self.close_game(kind, line, grace=self.crash_grace)
        if self.guard and self.foreign_oom:
            self.close_game("memory_guard", "the kernel's OOM killer is killing other processes: " + self.foreign_oom,
                            grace=0, hard=True)
        # Memory: the system is about to lose: close the game before the
        # kernel's own OOM, which on this machine has frozen it outright.
        if self.guard and self.critical_run >= 4:
            m, psi = rec.get("m", {}), rec.get("psi", {})
            thrash = (psi.get("mf") or 0) >= 40
            empty = m.get("avail", 1 << 30) < 0.03 * self.mem_total and (
                not self.swap_total or m.get("swapfree", 0) < 0.10 * self.swap_total)
            if thrash or empty:
                self.close_game("memory_guard", "; ".join(crit), grace=0, hard=True)
        # Hang: frames had been coming, then nothing at all for minutes.
        g = rec.get("g", {})
        if self.hang_s > 0 and (self.presents_total > 0 or self.stats_frames_seen > 0):
            last_frame = self.last_present or self.last_frame_line
            quiet_frames = now - last_frame if last_frame else 0
            quiet_log = now - self.last_log_growth
            cpu = g.get("cpu")
            if cpu is not None and cpu < 5:
                if self.low_cpu_since is None:
                    self.low_cpu_since = now
            elif cpu is not None:
                self.low_cpu_since = None
            idle = self.low_cpu_since is not None and now - self.low_cpu_since >= self.hang_s
            if quiet_frames >= self.hang_s and quiet_log >= self.hang_s and idle:
                self.close_game("hang", f"no frames for {quiet_frames:.0f} s, no log output for {quiet_log:.0f} s, game CPU {cpu}%", grace=0)

    # --- the loop ------------------------------------------------------------------------

    def run(self):
        # Small stacks: with MCL_FUTURE every page a thread touches stays in
        # RAM, and the default 8 MiB stacks would be touched only a little
        # anyway, but keep them small. MCL_ONFAULT locks pages as they are
        # used instead of all of a mapping at once.
        threading.stack_size(512 * 1024)
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            locked = libc.mlockall(1 | 2 | 4) == 0  # MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT
        except OSError:
            locked = False
        self.event("sampler_start", pid=os.getpid(), interval_s=self.interval, level=self.level_name,
                   mlock=locked, unit=self.unit, gpu=self.gpu and self.gpu["pci"], disk=self.disk,
                   guard=self.guard, hang_kill_s=self.hang_s, crash_grace_s=self.crash_grace)
        threading.Thread(target=self.syncer, name="sync", daemon=True).start()
        threading.Thread(target=self.journal_reader, name="journal", daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        t0 = time.monotonic()
        next_at = t0
        last = t0
        exit_file = self.dir / C.EXIT
        end_reason = None
        while not self.stop.is_set():
            now = time.monotonic()
            lag_ms = max(0.0, (now - next_at) * 1000)
            dt = now - last
            last = now
            try:
                rec, hits = self.sample(now, dt)
            except Exception as e:  # never die on one bad read
                self.event("sample_error", error=repr(e)[:300])
                rec, hits = {"t": round(time.time(), 3)}, []
            if rec.get("log", {}).get("fps") is not None:
                self.last_frame_line = now
            rec["lag"] = round(lag_ms, 1)
            crit = self.assess(rec, lag_ms, now)
            rec["lvl"] = self.lvl
            self.write(self.tel, rec)
            self.lags.append(lag_ms)
            self.watchdog(rec, crit, hits, now)
            self.n += 1
            # Sync cadence by level.
            every = (10.0, 2.0, 0.0)[self.lvl]
            if now - self.last_sync >= every:
                self.last_sync = now
                self.sync_now.set()
            # The end: the game's scope came and went, or run.sh wrote its exit.
            if self.scope_seen and self.scope_dir is None:
                end_reason = "scope ended"
                break
            if exit_file.exists() and (self.scope_dir is None or not self.scope_dir.exists()):
                end_reason = "run.sh finished"
                break
            if not self.scope_seen and exit_file.exists() and time.time() - exit_file.stat().st_mtime > 10:
                end_reason = "game never started"
                break
            next_at += self.interval
            if next_at < now:  # fell behind: do not try to catch up in a burst
                next_at = now + self.interval
            self.stop.wait(max(0.0, next_at - time.monotonic()))
        if end_reason is None:
            end_reason = "sampler stopped"
        self.finish(end_reason)

    def finish(self, reason):
        # The log's last lines may hold the reason; read what is left.
        try:
            _, hits = self.tail_log()
            for kind, line in hits:
                self.event("game_failure", kind=kind, line=line)
                if not self.crash_seen:
                    self.crash_seen = {"kind": kind, "line": line, "t": time.time()}
        except Exception:
            pass
        ru = resource.getrusage(resource.RUSAGE_SELF)
        wall = time.time() - self.started
        cpu_s = ru.ru_utime + ru.ru_stime
        lags = sorted(self.lags)
        over = {
            "wall_s": round(wall, 1), "cpu_s": round(cpu_s, 2),
            "cpu_pct_one_core": round(100 * cpu_s / wall, 3) if wall else None,
            "cpu_pct_machine": round(100 * cpu_s / wall / NCPU, 4) if wall else None,
            "max_rss_mib": round(ru.ru_maxrss / 1024, 1), "samples": self.n,
            "bytes_written": self.bytes_written, "syncs": self.sync_count, "sync_ms_max": round(self.sync_ms_max, 1),
            "lag_ms_p50": round(C.pct(lags, 0.5) or 0, 1), "lag_ms_p99": round(C.pct(lags, 0.99) or 0, 1),
            "lag_ms_max": round(lags[-1], 1) if lags else 0,
        }
        self.event("sampler_end", reason=reason, overhead=over, closed=self.closing, crash=self.crash_seen)
        self.stop.set()
        if self.journal:
            try:
                self.journal.terminate()
            except OSError:
                pass
        final = probe.system_state(self.gpu)
        C.write_json(self.dir / "final_state.json", final)
        for fd in (self.tel, self.ev, self.kern):
            try:
                os.fdatasync(fd)
                os.close(fd)
            except OSError:
                pass
        try:
            (self.dir / C.RUNNING).unlink()
        except OSError:
            pass
        # The report, now that everything is on disk.
        try:
            import analyze
            analyze.analyze(self.dir, quiet=True)
        except Exception as e:
            with open(self.dir / "analysis_error.txt", "w") as f:
                f.write(repr(e))


def main(argv):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--unit")
    ap.add_argument("--level", default="normal")
    ap.add_argument("--interval", type=float)
    a = ap.parse_args(argv)
    Sampler(a.session, a.unit, a.level, a.interval).run()


if __name__ == "__main__":
    main(sys.argv[1:])
