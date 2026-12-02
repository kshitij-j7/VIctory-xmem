"""Shared pieces of the session monitor: where sessions live, reading them.

Everything here is standard library only and cheap to import: the sampler
imports this module too.
"""

import json
import os
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SESSIONS = Path(os.environ.get("VMON_DIR") or ROOT / "local" / "sessions")
ANSI = re.compile(rb"\x1b\[[0-9;]*m")
ANSI_S = re.compile(r"\x1b\[[0-9;]*m")

# Session files.
META = "meta.json"
RUNNING = "RUNNING"
TELEMETRY = "telemetry.jsonl"
EVENTS = "events.jsonl"
KERNEL = "kernel.jsonl"
GAME_LOG = "game.log"
FRAMES = "frames.bin"
EXIT = "exit.json"
RECOVERED = "recovered.json"
REPORT = "report.md"
SUMMARY = "summary.json"
SNAPSHOTS = "snapshots"


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    except OSError:
        return ""


def now_iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t if t is not None else time.time()))


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    """Write atomically (temp file, fsync, rename) so a power loss leaves the
    old or the new version, never half of one."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=False, default=str)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_jsonl(path):
    """Records of a JSON-lines file. A power loss can leave the last line
    cut, or a run of zero bytes where the file grew but its data never
    reached the disk: such lines are skipped, not fatal."""
    out = []
    try:
        with open(path, "rb") as f:
            for raw in f:
                raw = raw.strip(b"\x00 \r\n")
                if not raw:
                    continue
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def sessions():
    """Session folders, oldest first."""
    if not SESSIONS.is_dir():
        return []
    return sorted(p for p in SESSIONS.iterdir() if p.is_dir() and (p / META).exists())


def resolve(ref):
    """A session folder from an id, a unique prefix or suffix of one, a path,
    `last`/`latest`, or `-N` (Nth newest)."""
    all_ = sessions()
    if ref in (None, "", "last", "latest"):
        if not all_:
            raise SystemExit("no sessions recorded yet")
        return all_[-1]
    if re.fullmatch(r"-\d+", ref):
        n = int(ref[1:])
        if n < 1 or n > len(all_):
            raise SystemExit(f"only {len(all_)} sessions")
        return all_[-n]
    p = Path(ref)
    if p.is_dir() and (p / META).exists():
        return p.resolve()
    hits = [s for s in all_ if s.name == ref] or [s for s in all_ if s.name.startswith(ref) or s.name.endswith(ref) or ref in s.name]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise SystemExit(f"no session matches {ref!r}")
    raise SystemExit(f"{ref!r} matches {len(hits)} sessions: " + ", ".join(h.name for h in hits[:6]))


def strip_ansi(s):
    return ANSI_S.sub("", s)


def mib(nbytes):
    return nbytes / 1048576.0


def fmt_s(seconds):
    if seconds is None:
        return "-"
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def pct(values, q):
    """The q-quantile (0..1) of a list, by linear interpolation."""
    if not values:
        return None
    v = sorted(values)
    if len(v) == 1:
        return v[0]
    pos = q * (len(v) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def median(values):
    return pct(values, 0.5)
