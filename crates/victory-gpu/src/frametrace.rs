//! Per-frame timing for the session monitor (`tools/monitor`).
//!
//! `VICTORY_FRAME_TRACE=<file>`: every host present appends one 32-byte
//! record to `<file>` (`run.sh` points it into the session folder). The
//! presenting thread only pushes the record into a buffer behind a lock no
//! other thread takes on its way; a thread of ours writes the buffer out once
//! a second, so a crash loses at most the last second. Unset: one load of a
//! `OnceLock` per present, nothing else.
//!
//! What a record says, of the time since the previous present (all deltas
//! of counters that are counted anyway, so nothing is timed twice):
//! submissions prepared and the card waited for (`host::SUBMISSION_US`'s
//! twins), the title's sleep in its frame waits (`frame::wait`), draws, title
//! pages moved to and from the card and the time spent moving them
//! (`um::residency`), and frames the title began.
//!
//! Layout (little endian), read by `tools/monitor/frametrace.py`:
//! - header, 32 bytes: `b"VFTRACE1"`, u32 version (1), u32 record size
//!   (32), u64 Unix time in ns at the origin, u64 process id.
//! - records, 32 bytes, kind in the last byte:
//!   - kind 0, a present: u64 ns since the origin; u32 µs preparing
//!     submissions; u32 µs waiting for the card; u32 µs the title slept for
//!     its frame clock; u32 µs moving pages; u16 draws; u16 pages up; u16
//!     pages down; u8 frames begun; u8 kind (all counts saturate).
//!   - kind 1, an anchor (every 5 s): u64 ns since the origin; u64 Unix time
//!     in ns; 15 bytes of zeros; u8 kind. The reader maps our clock to the
//!     system's with the nearest anchor, so drift does not build up.

use std::io::Write;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::clock::Instant;

/// Since the start: µs preparing submissions, µs waiting for the card (the
/// same sums as `host::SUBMISSION_US`, which the frame-rate line empties).
pub(crate) static SUBMISSION_TOTAL_US: [AtomicU64; 2] = [const { AtomicU64::new(0) }; 2];
/// Since the start: µs the title's frame waits slept (`frame::wait`).
pub(crate) static PACE_TOTAL_US: AtomicU64 = AtomicU64::new(0);

const RECORD: usize = 32;
const ANCHOR_EVERY: Duration = Duration::from_secs(5);

struct Last {
    cpu: u64,
    gpu: u64,
    pace: u64,
    moving: u64,
    draws: u64,
    up: u64,
    down: u64,
    begun: u64,
}

struct Trace {
    origin: Instant,
    state: Mutex<(Vec<u8>, Last)>,
}

fn unix_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_nanos() as u64)
}

fn counters() -> Last {
    #[cfg(windows)]
    let ([up, down, moving], draws) = (crate::um::residency::moved(), crate::draw::drawn());
    // (Built elsewhere only for `frame`'s tests, which never trace.)
    #[cfg(not(windows))]
    let ([up, down, moving], draws) = ([0; 3], 0);
    Last {
        cpu: SUBMISSION_TOTAL_US[0].load(Relaxed),
        gpu: SUBMISSION_TOTAL_US[1].load(Relaxed),
        pace: PACE_TOTAL_US.load(Relaxed),
        moving,
        draws,
        up,
        down,
        begun: crate::frame::current(),
    }
}

fn trace() -> Option<&'static Trace> {
    static TRACE: OnceLock<Option<Trace>> = OnceLock::new();
    TRACE
        .get_or_init(|| {
            let path = std::env::var_os("VICTORY_FRAME_TRACE")?;
            let mut file = match std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&path)
            {
                Ok(f) => f,
                Err(e) => {
                    tracing::warn!(path = ?path, %e, "frame trace: not opened");
                    return None;
                }
            };
            let origin = Instant::now();
            let mut header = Vec::with_capacity(RECORD);
            header.extend_from_slice(b"VFTRACE1");
            header.extend_from_slice(&1u32.to_le_bytes());
            header.extend_from_slice(&(RECORD as u32).to_le_bytes());
            header.extend_from_slice(&unix_ns().to_le_bytes());
            header.extend_from_slice(&u64::from(std::process::id()).to_le_bytes());
            if let Err(e) = file.write_all(&header) {
                tracing::warn!(%e, "frame trace: header not written");
                return None;
            }
            let spawned = std::thread::Builder::new()
                .name("victory-frame-trace".into())
                .spawn(move || writer(file));
            if let Err(e) = spawned {
                tracing::warn!(%e, "frame trace: no writer thread");
                return None;
            }
            tracing::info!(path = ?path, "frame trace: a record per present");
            Some(Trace {
                origin,
                state: Mutex::new((Vec::with_capacity(RECORD * 256), counters())),
            })
        })
        .as_ref()
}

fn anchor(t: &Trace, out: &mut Vec<u8>) {
    let ns = t.origin.elapsed().as_nanos() as u64;
    out.extend_from_slice(&ns.to_le_bytes());
    out.extend_from_slice(&unix_ns().to_le_bytes());
    out.extend_from_slice(&[0; 15]);
    out.push(1);
}

/// The writer: once a second, what the presents left in the buffer. A failed
/// write ends the trace (a full disk must not cost a thread spinning).
fn writer(mut file: std::fs::File) {
    let mut out = Vec::new();
    let mut anchored: Option<Instant> = None;
    loop {
        std::thread::sleep(Duration::from_secs(1));
        let Some(t) = trace() else { continue };
        if anchored.is_none_or(|a| a.elapsed() >= ANCHOR_EVERY) {
            anchor(t, &mut out);
            anchored = Some(Instant::now());
        }
        {
            let mut state = t.state.lock().unwrap_or_else(|e| e.into_inner());
            out.append(&mut state.0);
        }
        if out.is_empty() {
            continue;
        }
        if let Err(e) = file.write_all(&out) {
            tracing::warn!(%e, "frame trace: write failed; no more records");
            return;
        }
        out.clear();
    }
}

fn sat16(n: u64) -> u16 {
    n.min(u64::from(u16::MAX)) as u16
}

fn sat32(n: u64) -> u32 {
    n.min(u64::from(u32::MAX)) as u32
}

/// A host present: one record.
pub(crate) fn presented() {
    let Some(t) = trace() else { return };
    let ns = t.origin.elapsed().as_nanos() as u64;
    let now = counters();
    let mut state = t.state.lock().unwrap_or_else(|e| e.into_inner());
    let (buf, last) = &mut *state;
    buf.extend_from_slice(&ns.to_le_bytes());
    buf.extend_from_slice(&sat32(now.cpu.saturating_sub(last.cpu)).to_le_bytes());
    buf.extend_from_slice(&sat32(now.gpu.saturating_sub(last.gpu)).to_le_bytes());
    buf.extend_from_slice(&sat32(now.pace.saturating_sub(last.pace)).to_le_bytes());
    buf.extend_from_slice(&sat32(now.moving.saturating_sub(last.moving)).to_le_bytes());
    buf.extend_from_slice(&sat16(now.draws.saturating_sub(last.draws)).to_le_bytes());
    buf.extend_from_slice(&sat16(now.up.saturating_sub(last.up)).to_le_bytes());
    buf.extend_from_slice(&sat16(now.down.saturating_sub(last.down)).to_le_bytes());
    buf.push(now.begun.saturating_sub(last.begun).min(255) as u8);
    buf.push(0);
    *last = now;
    // A writer that stopped must not let the buffer grow without end.
    if buf.len() > RECORD << 16 {
        buf.clear();
    }
}
