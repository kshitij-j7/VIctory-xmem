"""What this machine can report, and one-off snapshots of its state.

Detection, not assumption: every metric the sampler uses is looked for here
and its availability recorded in the session (`meta.json: capabilities`),
so a missing value in the time series can be told apart from a zero.
"""

import errno
import glob
import os
import re
import struct
import subprocess
from pathlib import Path

PCI = Path("/sys/bus/pci/devices")


def read(path, n=65536):
    """Text of a small kernel file, or None (missing, denied, busy)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        return os.pread(fd, n, 0).decode(errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def read_status(path, n=65536):
    """(text or None, why) for capability reports."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return None, "missing"
    except PermissionError:
        return None, "denied"
    except OSError as e:
        return None, errno.errorcode.get(e.errno, str(e.errno))
    try:
        return os.pread(fd, n, 0).decode(errors="replace"), "ok"
    except OSError as e:
        if e.errno == errno.EBUSY:
            return None, "busy (GPU in runtime suspend)"
        return None, errno.errorcode.get(e.errno, str(e.errno))
    finally:
        os.close(fd)


def kv(text, sep=None):
    out = {}
    for line in (text or "").splitlines():
        parts = line.split(sep) if sep else line.split()
        if len(parts) >= 2:
            out[parts[0].rstrip(":")] = parts[1].strip()
    return out


# --- GPUs -----------------------------------------------------------------


def gpus():
    """amdgpu devices: pci address, VRAM/GTT totals, hwmon, render node."""
    out = []
    for dev in sorted(PCI.iterdir()):
        if not (dev / "mem_info_vram_total").exists():
            continue
        try:
            vram = int((dev / "mem_info_vram_total").read_text())
            gtt = int((dev / "mem_info_gtt_total").read_text())
        except (OSError, ValueError):
            continue
        hw = sorted(glob.glob(str(dev / "hwmon" / "hwmon*")))
        render = None
        for node in glob.glob(str(dev / "drm" / "renderD*")):
            render = "/dev/dri/" + os.path.basename(node)
        out.append({
            "pci": dev.name,
            "device": (read(dev / "device") or "").strip(),
            "vram_mib": vram >> 20,
            "gtt_mib": gtt >> 20,
            "hwmon": hw[0] if hw else None,
            "render": render,
            "sys": str(dev),
        })
    return out


def dgpu(prefer=None):
    """The discrete card: DRI_PRIME's choice if it names one, else the one
    with the most VRAM (the APU's carve-out is small)."""
    cards = gpus()
    if not cards:
        return None
    if prefer:
        m = re.search(r"pci-([0-9a-f]{4})_([0-9a-f]{2})_([0-9a-f]{2})_([0-9a-f])", prefer)
        if m:
            want = f"{m[1]}:{m[2]}:{m[3]}.{m[4]}"
            for c in cards:
                if c["pci"] == want:
                    return c
    return max(cards, key=lambda c: c["vram_mib"])


# gpu_metrics: header (u16 size, u8 format, u8 content), then a layout per
# version (include/linux/kgd_pp_interface.h). Navi 22 (sienna cichlid)
# reports v1.3. Only layouts checked against their size are decoded.
_V13 = struct.Struct("<HBB" "6H" "3H" "H" "Q" "Q" "7H" "7H" "I" "H" "H" "H" "H" "I" "I" "4H" "Q" "3H" "H" "Q")


def gpu_metrics(raw):
    """Decode gpu_metrics bytes into a small dict, or None if the layout is
    not one known here. Temperatures in °C, power in W, clocks in MHz."""
    if not raw or len(raw) < 4:
        return None
    size, fmt, content = struct.unpack_from("<HBB", raw)
    if fmt == 1 and content == 3 and size == _V13.size and len(raw) >= size:
        v = _V13.unpack_from(raw)
        temps = v[3:9]
        edge, hot, mem = temps[0], temps[1], temps[2]
        # Some firmwares give centidegrees.
        scale = 100.0 if hot not in (0xFFFF,) and hot > 1000 else 1.0
        def t(x):
            return None if x == 0xFFFF else round(x / scale, 1)
        def n(x):
            return None if x == 0xFFFF else x
        gfx_act, umc_act, mm_act, power = v[9], v[10], v[11], v[12]
        avg_clk = v[15:22]
        cur_clk = v[22:29]
        throttle = v[29]
        fan, lw, ls = v[30], v[31], v[32]
        return {
            "te": t(edge), "tj": t(hot), "tm": t(mem),
            "act": n(gfx_act), "umc": n(umc_act), "mm": n(mm_act),
            "pw": n(power),
            "sclk": n(avg_clk[0]), "mclk": n(avg_clk[2]),
            "sclk_now": n(cur_clk[0]),
            "thr": throttle,
            "fan": n(fan),
            "lw": n(lw), "ls": None if ls == 0xFFFF else ls / 10.0,
        }
    return None


# Sienna cichlid's throttle_status bits (smu_v11_0_7 ppsmc): which limiter
# held the clocks down in the last interval.
THROTTLE_BITS = {
    0: "PPT0", 1: "PPT1", 2: "PPT2", 3: "PPT3", 4: "SPL", 5: "FPPT", 6: "SPPT", 7: "SPPT_APU",
    8: "TDC_GFX", 9: "TDC_SOC", 10: "TDC_MEM", 11: "TDC_VDD", 12: "TDC_CVIP", 13: "EDC_CPU", 14: "EDC_GFX",
    15: "APCC",
    16: "TEMP_GPU", 17: "TEMP_CORE", 18: "TEMP_MEM", 19: "TEMP_EDGE", 20: "TEMP_HOTSPOT", 21: "TEMP_SOC",
    22: "TEMP_VR_GFX", 23: "TEMP_VR_SOC", 24: "TEMP_VR_MEM0", 25: "TEMP_VR_MEM1", 26: "TEMP_LIQUID0",
    27: "TEMP_LIQUID1", 28: "VRHOT0", 29: "VRHOT1", 30: "PROCHOT_CPU", 31: "PROCHOT_GFX",
}


def throttle_names(bits):
    return [name for b, name in THROTTLE_BITS.items() if bits and bits >> b & 1]


def k10temp():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if (read(h + "/name") or "").strip() == "k10temp":
            return h
    return None


def nvme_disk(path):
    """The block device (whole disk) a path lives on, for /proc/diskstats."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    major, minor = os.major(st.st_dev), os.minor(st.st_dev)
    link = Path(f"/sys/dev/block/{major}:{minor}")
    try:
        real = link.resolve()
    except OSError:
        return None
    # A partition's parent folder is its disk.
    if (real / "partition").exists():
        real = real.parent
    return real.name


def capabilities(gpu):
    """Which metric sources answer, and why not when they do not."""
    caps = {}
    for name, path in [
        ("psi_memory", "/proc/pressure/memory"), ("psi_io", "/proc/pressure/io"),
        ("psi_cpu", "/proc/pressure/cpu"), ("kmsg", "/dev/kmsg"),
        ("cpu_avg_freq", "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_avg_freq"),
        ("cpu_cur_freq", "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"),
        ("ttm_page_pool", "/sys/kernel/debug/ttm/page_pool"),
        ("amdgpu_pm_info", "/sys/kernel/debug/dri/1/amdgpu_pm_info"),
    ]:
        caps[name] = read_status(path, 4096)[1]
    if gpu:
        d = gpu["sys"]
        for f in ["mem_info_vram_used", "mem_info_vis_vram_used", "mem_info_gtt_used",
                  "gpu_busy_percent", "mem_busy_percent", "gpu_metrics", "pcie_bw",
                  "power_state", "power/runtime_status", "pp_dpm_pcie"]:
            caps["gpu:" + f] = read_status(f"{d}/{f}", 4096)[1]
        raw = None
        try:
            fd = os.open(f"{d}/gpu_metrics", os.O_RDONLY)
            try:
                raw = os.pread(fd, 4096, 0)
            finally:
                os.close(fd)
        except OSError:
            pass
        if raw:
            size, fmt, content = struct.unpack_from("<HBB", raw)
            caps["gpu_metrics_layout"] = f"v{fmt}.{content} {size} bytes" + (
                " (decoded)" if gpu_metrics(raw) else " (not decoded here)")
        if gpu.get("hwmon"):
            for f in ["temp2_input", "power1_average", "freq1_input"]:
                caps["gpu_hwmon:" + f] = read_status(f"{gpu['hwmon']}/{f}", 64)[1]
    caps["k10temp"] = "ok" if k10temp() else "missing"
    caps["drm_fdinfo"] = "per process, read at run time"
    caps["perf_events"] = "paranoid=" + (read("/proc/sys/kernel/perf_event_paranoid") or "?").strip()
    return caps


# --- system state ---------------------------------------------------------


def meminfo():
    out = {}
    for line in (read("/proc/meminfo") or "").splitlines():
        p = line.split()
        if len(p) >= 2:
            out[p[0].rstrip(":")] = int(p[1])
    return out


def psi(resource):
    out = {}
    for line in (read(f"/proc/pressure/{resource}") or "").splitlines():
        kind, *fields = line.split()
        out[kind] = {k: float(v) for k, v in (f.split("=") for f in fields)}
    return out


def run(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def top_processes(n=8):
    """The biggest processes by resident memory (MiB), any user."""
    rows = []
    page = os.sysconf("SC_PAGE_SIZE")
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        st = read(f"/proc/{pid}/stat", 1024)
        if not st:
            continue
        r = st.rfind(")")
        comm = st[st.find("(") + 1:r]
        fields = st[r + 2:].split()
        try:
            rss = int(fields[21]) * page >> 20
        except (IndexError, ValueError):
            continue
        rows.append((rss, int(pid), comm))
    rows.sort(reverse=True)
    return [{"pid": p, "comm": c, "rss_mib": r} for r, p, c in rows[:n]]


def earlyoom():
    active = run(["systemctl", "is-active", "earlyoom"]) or "inactive"
    args = None
    pid = run(["pgrep", "-x", "earlyoom"])
    if pid:
        try:
            args = Path(f"/proc/{pid.split()[0]}/cmdline").read_bytes().replace(b"\0", b" ").decode().strip()
        except OSError:
            pass
    return {"active": active, "cmdline": args}


def journald():
    """Is the journal persistent, and how often does it reach the disk."""
    conf = run(["systemd-analyze", "cat-config", "systemd/journald.conf"]) or ""
    settings = {}
    for line in conf.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            settings[k.strip()] = v.strip()
    storage = settings.get("Storage", "auto (default)")
    persistent = os.path.isdir("/var/log/journal") and not storage.startswith(("volatile", "none"))
    return {
        "storage": storage,
        "persistent": persistent,
        "sync_interval": settings.get("SyncIntervalSec", "5min (default)"),
    }


def sysctls():
    out = {}
    for k in ["vm/swappiness", "vm/overcommit_memory", "vm/min_free_kbytes", "vm/watermark_scale_factor",
              "vm/dirty_expire_centisecs", "vm/page-cluster", "kernel/sysrq", "kernel/dmesg_restrict",
              "kernel/perf_event_paranoid"]:
        v = read(f"/proc/sys/{k}")
        if v is not None:
            out[k.replace("/", ".")] = v.strip()
    out["thp"] = (read("/sys/kernel/mm/transparent_hugepage/enabled") or "").strip()
    for p in ["pages_limit", "page_pool_size", "dma32_pages_limit"]:
        v = read(f"/sys/module/ttm/parameters/{p}")
        if v is not None:
            out["ttm." + p] = int(v)
    return out


def swaps():
    rows = []
    for line in (read("/proc/swaps") or "").splitlines()[1:]:
        p = line.split()
        if len(p) >= 5:
            rows.append({"name": p[0], "type": p[1], "size_mib": int(p[2]) >> 10, "used_mib": int(p[3]) >> 10, "prio": int(p[4])})
    zram = sorted(os.path.basename(z) for z in glob.glob("/sys/block/zram*"))
    return {"devices": rows, "zram": zram}


def cpu_info():
    out = {"cpus": os.cpu_count()}
    for line in (read("/proc/cpuinfo", 8192) or "").splitlines():
        if line.startswith("model name"):
            out["model"] = line.split(":", 1)[1].strip()
            break
    d = "/sys/devices/system/cpu/cpu0/cpufreq/"
    for f in ["scaling_driver", "scaling_governor", "energy_performance_preference", "cpuinfo_max_freq"]:
        v = read(d + f)
        if v is not None:
            out[f] = v.strip()
    boost = read("/sys/devices/system/cpu/cpufreq/boost")
    if boost is not None:
        out["boost"] = boost.strip()
    prof = read("/sys/firmware/acpi/platform_profile")
    if prof is not None:
        out["platform_profile"] = prof.strip()
    return out


def power_supply():
    out = {}
    for ps in glob.glob("/sys/class/power_supply/*"):
        name = os.path.basename(ps)
        online = read(ps + "/online")
        cap = read(ps + "/capacity")
        if online is not None:
            out[name] = {"online": online.strip()}
        elif cap is not None:
            out[name] = {"capacity": cap.strip(), "status": (read(ps + "/status") or "").strip()}
    return out


def gpu_state(gpu):
    if not gpu:
        return None
    d = gpu["sys"]
    out = {}
    for f in ["mem_info_vram_used", "mem_info_vis_vram_used", "mem_info_gtt_used", "mem_info_vram_total",
              "mem_info_vis_vram_total", "mem_info_gtt_total"]:
        v = read(f"{d}/{f}")
        if v is not None:
            out[f.replace("mem_info_", "") + "_mib"] = int(v) >> 20
    for f in ["power_state", "power/runtime_status", "power/control", "current_link_speed", "current_link_width",
              "max_link_speed", "max_link_width", "power_dpm_force_performance_level", "vbios_version"]:
        v, why = read_status(f"{d}/{f}", 4096)
        out[f] = v.strip() if v is not None else why
    # The link the card actually trains to on this laptop: its own port
    # reports the switch's x16, the pp table the real one.
    v, why = read_status(f"{d}/pp_dpm_pcie", 4096)
    out["pp_dpm_pcie"] = v.strip().replace("\n", " | ") if v else why
    # The upstream port of the switch the card sits behind.
    try:
        up = Path(d).resolve().parent.parent
        for f in ["current_link_speed", "current_link_width"]:
            v = read(up / f)
            if v is not None:
                out["root_port_" + f] = v.strip()
        out["root_port"] = up.name
    except OSError:
        pass
    return out


def display():
    out = run(["xrandr", "--current"], timeout=2)
    if not out:
        return None
    modes = []
    for line in out.splitlines():
        m = re.match(r"(\S+) connected (?:primary )?(\d+x\d+)\+\d+\+\d+", line)
        if m:
            modes.append({"output": m[1], "mode": m[2]})
    cur = None
    m = re.search(r"current (\d+) x (\d+)", out)
    if m:
        cur = f"{m[1]}x{m[2]}"
    rates = re.findall(r"\s(\d+\.\d+)\*", out)
    return {"screen": cur, "outputs": modes, "refresh": rates[:2]}


def system_state(gpu=None):
    """What the machine looks like right now (before launch, at the end)."""
    mem = meminfo()
    st = {
        "mem_mib": {k: mem.get(k, 0) >> 10 for k in [
            "MemTotal", "MemAvailable", "MemFree", "Cached", "Shmem", "AnonPages", "SwapTotal", "SwapFree",
            "SwapCached", "Unevictable", "Mlocked", "SUnreclaim", "KReclaimable", "CmaFree"]},
        "psi": {r: psi(r) for r in ("memory", "io", "cpu")},
        "loadavg": (read("/proc/loadavg") or "").strip(),
        "uptime_s": float((read("/proc/uptime") or "0").split()[0]),
        "swaps": swaps(),
        "top_rss": top_processes(),
        "gpu": gpu_state(gpu),
    }
    return st
