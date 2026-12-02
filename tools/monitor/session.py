"""Session start (`begin`) and end (`end`), called by run.sh.

`begin` records what is about to run and on what (configuration with its
overrides, the binary and the source it came from, driver versions, the
machine's state) and starts the sampler as a user service of its own, out of
the game's cgroup, so neither the game's memory cap nor its end takes the
sampler with it. It prints the session folder: nothing else on stdout.
"""

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402
import probe  # noqa: E402

# Environment worth recording: what changes how the title, the translation
# layers and the driver behave. Never the whole environment.
ENV_KEEP = re.compile(r"^(VICTORY_|RADV_|MESA_|VKD3D_|DXVK_|WINE|PROTON|DRI_|AMD_|ACO_|VK_|GLIBC_TUNABLES|RAYON_|"
                      r"FSR4_|DISABLE_LSFGVK|MLFG_|CONSOLE$|KEEP_FREE$|JOBS$|MUTE$|PULSE_SINK$|MONITOR)")
ENV_DROP = re.compile(r"(TOKEN|SECRET|PASSWORD|KEY$)")

# Knobs run.sh itself reads (not the binary).
LAUNCHER_KNOBS = {"VICTORY_NATIVE_COMPUTE", "VICTORY_NATIVE_COMPUTE_ONLY", "VICTORY_GAME_DIR", "VICTORY_CACHE_DIR",
                  "VICTORY_DATA_DIR", "VICTORY_DXC", "VICTORY_DXIL", "VICTORY_FIDELITYFX_DIR", "VICTORY_FRAME_TRACE",
                  "VICTORY_WINE_VIEW_TREE"}


def git(cwd, *args, timeout=5):
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def git_state(path, diff_to=None):
    if not path or not (Path(path) / ".git").exists():
        return None
    head = git(path, "rev-parse", "HEAD")
    try:
        status = subprocess.run(["git", "-C", str(path), "status", "--porcelain", "--untracked-files=no"],
                                capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        status = ""
    st = {
        "path": str(path),
        "commit": head,
        "describe": git(path, "describe", "--always", "--dirty", "--tags"),
        "branch": git(path, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty_files": [line[3:] for line in status.splitlines() if len(line) > 3],
    }
    if diff_to and st["dirty_files"]:
        diff = git(path, "diff", "HEAD", timeout=10) or ""
        if diff:
            data = diff.encode()[: 512 * 1024]
            Path(diff_to).write_bytes(data)
            st["diff_file"] = Path(diff_to).name
            st["diff_sha256"] = hashlib.sha256(diff.encode()).hexdigest()[:16]
    return st


def exe_source(exe):
    """The source tree an executable was built from: the git checkout
    whose target folder holds it, or a `source` checkout next to that
    target folder (how local/experiments/* are laid out)."""
    exe = Path(exe).resolve()
    for parent in exe.parents:
        if parent.name.startswith("target"):
            base = parent.parent
            for cand in (base, base / "source"):
                if (cand / ".git").exists() and (cand / "Cargo.toml").exists():
                    return cand
            break
    return None


def binary_facts(exe):
    """Hash, size, time, and the VICTORY_* names the binary can read."""
    try:
        data = Path(exe).read_bytes()
    except OSError:
        return {"path": str(exe), "missing": True}, ()
    # Rust keeps string constants back to back, so names run into each
    # other in the binary: look each one up as a substring, not as a token.
    class Names:
        def __contains__(self, name):
            return name.encode() in data
    names = Names()
    st = os.stat(exe)
    return {
        "path": str(exe),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": st.st_size,
        "mtime": C.now_iso(st.st_mtime),
    }, names


def versions(env):
    out = {"kernel": os.uname().release}
    rel = probe.read("/etc/os-release") or ""
    m = re.search(r'PRETTY_NAME="([^"]+)"', rel)
    if m:
        out["os"] = m[1]
    deps = C.ROOT / "deps"
    # Mesa: the checkout and what the build says it is.
    mesa = deps / "mesa"
    if mesa.exists():
        out["mesa_git"] = git(mesa, "describe", "--always", "--dirty")
        out["mesa_commit"] = git(mesa, "rev-parse", "HEAD")
        v = probe.read(mesa / "VERSION")
        if v:
            out["mesa_version"] = v.strip()
    vk = deps / "vkd3d"
    if vk.exists():
        out["vkd3d_git"] = git(vk, "describe", "--always", "--dirty", "--tags")
        out["vkd3d_commit"] = git(vk, "rev-parse", "HEAD")
    proton = env.get("PROTON_DIR") or env.get("PROTON")
    if proton:
        v = probe.read(Path(proton) / "version")
        out["proton"] = (v or Path(proton).name).strip()
    wine = env.get("WINE_BIN")
    if wine and not proton:
        out["wine"] = probe.run([wine, "--version"], timeout=5)
    patches = {}
    for p in sorted((C.ROOT / "patches").glob("*.patch")):
        patches[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
    out["patches"] = patches
    icd = env.get("VK_DRIVER_FILES")
    if icd:
        out["vk_icd"] = icd
    return out


def effective_env(env):
    return {k: v for k, v in sorted(env.items()) if ENV_KEEP.match(k) and not ENV_DROP.search(k)}


def knob_audit(env, binary_names, launcher_text):
    set_knobs = sorted(k for k in env if k.startswith("VICTORY_"))
    unknown = [k for k in set_knobs
               if k not in binary_names and k not in LAUNCHER_KNOBS and k not in launcher_text]
    return {"set": set_knobs, "not_read_by_binary": unknown}


def session_id(mode, env):
    tag = "-".join(x for x in [env.get("CONSOLE"), env.get("VICTORY_OUTPUT")] if x)
    tag = re.sub(r"[^A-Za-z0-9x.-]+", "-", tag)
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{mode}" + (f"-{tag}" if tag else "") + f"-{secrets.token_hex(2)}"


def begin(args):
    env = dict(os.environ)
    try:
        import recover
        recover.recover_all(quiet=True)
    except Exception as e:  # recovery must never stop a launch
        print(f"monitor: recovery of earlier sessions failed: {e!r}", file=sys.stderr)
    C.SESSIONS.mkdir(parents=True, exist_ok=True)
    sid = session_id(args.mode, env)
    d = C.SESSIONS / sid
    d.mkdir()
    (d / C.RUNNING).write_text(f"{C.boot_id()}\n")
    gpu = probe.dgpu(env.get("DRI_PRIME"))
    exe_info, names = binary_facts(args.exe)
    src = exe_source(args.exe)
    launcher_text = ""
    for f in ("run.sh", "env.sh", "tools/play-wine.sh"):
        launcher_text += probe.read(C.ROOT / f, 1 << 20) or ""
    level = args.level if args.level in ("normal", "deep") else "normal"
    meta = {
        "id": sid,
        "mode": args.mode,
        "created": time.time(),
        "created_iso": C.now_iso(),
        "boot_id": C.boot_id(),
        "unit": args.unit,
        "monitor": {
            "level": level,
            "guard": env.get("MONITOR_GUARD", "1"),
            "hang_kill_s": float(env.get("MONITOR_HANG_KILL_S", "180")),
            "crash_grace_s": float(env.get("MONITOR_CRASH_GRACE_S", "15")),
        },
        "launch": {
            "exe": exe_info,
            "args": args.rest,
            "memory_cap_mib": args.cap,
            "keep_free_mib": env.get("KEEP_FREE"),
            "game_dir": env.get("GAME"),
            "run_conf": probe.read(C.ROOT / "run.conf"),
        },
        "config": {k: env.get(k) for k in ["CONSOLE", "VICTORY_OUTPUT", "VICTORY_RENDER_SCALE", "VICTORY_UPSCALER",
                                            "VICTORY_FSR_4K", "VICTORY_FULLSCREEN", "VICTORY_FULLSCREEN_RES",
                                            "VICTORY_BVH_BUILDER", "VICTORY_BVH_HARDWARE", "VICTORY_PAGES",
                                            "VICTORY_FRAME_INTERVAL_MS", "VICTORY_SKIP_BINK", "RADV_PERFTEST",
                                            "MUTE", "KEEP_FREE"] if env.get(k) is not None},
        "knobs": knob_audit(env, names, launcher_text),
        "env": effective_env(env),
        "git": {"repo": git_state(C.ROOT, d / "repo.diff"),
                "binary_source": git_state(src, d / "source.diff") if src and src.resolve() != C.ROOT else None},
        "versions": versions(env),
        "hardware": {"cpu": probe.cpu_info(), "gpus": probe.gpus(), "dgpu": gpu and gpu["pci"],
                     "display": probe.display(), "power": probe.power_supply(),
                     "disk": probe.nvme_disk(C.ROOT)},
        "system_before": probe.system_state(gpu),
        "sysctl": probe.sysctls(),
        "earlyoom": probe.earlyoom(),
        "journald": probe.journald(),
        "capabilities": probe.capabilities(gpu),
    }
    C.write_json(d / C.META, meta)
    unknown = meta["knobs"]["not_read_by_binary"]
    if unknown:
        print(f"monitor: set but never read by {Path(args.exe).name}: {', '.join(unknown)}", file=sys.stderr)
    # The sampler, as a user service of its own.
    unit = "vmon-" + sid[-24:].replace(".", "-")
    cmd = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}", "--property=Type=exec",
           f"--working-directory={C.ROOT}", f"--setenv=DRI_PRIME={env.get('DRI_PRIME', '')}",
           f"--setenv=VMON_DIR={C.SESSIONS}",
           sys.executable, str(Path(__file__).with_name("sampler.py")), str(d), f"--unit={args.unit}",
           f"--level={level}"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"monitor: the sampler did not start ({r.stderr.strip()}); the session keeps its metadata only",
              file=sys.stderr)
        meta["sampler_unit"] = None
    else:
        meta["sampler_unit"] = unit
    C.write_json(d / C.META, meta)
    print(d)


def end(args):
    d = Path(args.session)
    rc = args.rc
    rec = {"rc": rc, "t": time.time(), "iso": C.now_iso()}
    if rc > 128:
        rec["signal"] = rc - 128
    C.write_json(d / C.EXIT, rec)
    # The sampler sees the exit, finishes and writes the report.
    deadline = time.time() + args.wait
    while time.time() < deadline and (d / C.RUNNING).exists():
        time.sleep(0.5)
    if (d / C.RUNNING).exists():
        print(f"monitor: the sampler is still finishing; report later with ./run.sh report {d.name}")
        return
    s = C.read_json(d / C.SUMMARY)
    if not s:
        print(f"monitor: no summary written for {d.name} (see {d}/analysis_error.txt)")
        return
    print()
    print(f"session {d.name}: {s.get('outcome', {}).get('text', '?')}")
    for line in s.get("headline", []):
        print("  " + line)
    print(f"report: {d / C.REPORT}")
