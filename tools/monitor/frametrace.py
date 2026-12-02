"""Reader for `frames.bin`, written by `crates/victory-gpu/src/frametrace.rs`.

Keep the two in step: header b"VFTRACE1", u32 version, u32 record size,
u64 Unix ns at the origin, u64 pid; then 32-byte records, kind in the last
byte (0 present, 1 anchor mapping our clock to Unix time).
"""

import struct

HEADER = struct.Struct("<8sIIQQ")
FRAME = struct.Struct("<QIIIIHHHBB")
assert HEADER.size == 32 and FRAME.size == 32


def read(path):
    """{'pid', 'frames': [dict], 'anchors': n} or None if absent/unknown.

    Each frame: t (Unix seconds of the present), ms (since the previous
    present; None for the first), cpu/gpu/pace/move (ms over that interval),
    draws, up, down (pages), begun (title frames begun)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if len(data) < 32:
        return None
    magic, version, size, origin_ns, pid = HEADER.unpack_from(data)
    if magic != b"VFTRACE1" or version != 1 or size != 32:
        return None
    body = memoryview(data)[32: 32 + (len(data) - 32) // 32 * 32]
    anchor_t, anchor_unix = 0, origin_ns
    frames = []
    anchors = 0
    prev = None
    for t_ns, a, b, pace, move, draws, up, down, begun, kind in FRAME.iter_unpack(body):
        if kind == 1:
            # An anchor: a and b are the two halves of the Unix time in ns.
            unix = a | b << 32
            if unix:
                anchor_t, anchor_unix = t_ns, unix
                anchors += 1
            continue
        if kind != 0 or t_ns == 0 and a == 0 and b == 0 and draws == 0:
            # Unknown kinds, and zero runs a power loss leaves where data
            # never reached the disk.
            continue
        t = (anchor_unix + (t_ns - anchor_t)) / 1e9
        frames.append({
            "t": t,
            "ms": None if prev is None else (t_ns - prev) / 1e6,
            "cpu": a / 1000.0, "gpu": b / 1000.0, "pace": pace / 1000.0, "move": move / 1000.0,
            "draws": draws, "up": up, "down": down, "begun": begun,
        })
        prev = t_ns
    return {"pid": pid, "origin": origin_ns / 1e9, "frames": frames, "anchors": anchors}
