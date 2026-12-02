# Session monitor

Every `./play.sh` (or `./run.sh play`) is recorded as a session: what ran, on
what, how it performed, how it ended. It is built for this laptop's failure
modes (hard freezes under memory pressure, GTT exhaustion, crashes that hang
in the title's crash handler) and for comparing one change against another.

```sh
./play.sh                 # play, tracked (default)
./play.sh deep            # play with deep diagnostics
./play.sh off             # play without tracking
./play.sh report          # the last session: outcome, headline, recommendations (report --full: everything)
./play.sh sessions        # all sessions
./play.sh compare -1 -2   # the last two sessions side by side (any ids or unique parts of ids)
./play.sh recover         # finish sessions a freeze cut short (also runs at every launch)
./play.sh doctor          # what this machine can measure; advice (nothing is changed)
./play.sh clean --keep 30 --yes   # delete all but the newest 30 (a KEEP file protects a session)
./play.sh import local/run/*.log  # make sessions of logs from before the monitor
```

Settings work as before: `./play.sh CONSOLE=series-s VICTORY_OUTPUT=1280x720`.
`./run.sh play` is the same as `./play.sh`; `MONITOR=0|1|deep` chooses the level.

## What it does while you play

* **Watchdog.** Closes the game when it has failed:
  * on `VIctory: unhandled exception` or `host GPU device removed`, after a
    15 s grace (`MONITOR_CRASH_GRACE_S`). The new binary also ends itself
    10 s after an unhandled exception (`VICTORY_CRASH_EXIT_S`, 0 to disable).
    Before this, the title's crash handler kept the process alive for about
    14 minutes. On 2026-12-02 one such run kept allocating until the kernel
    ran out of memory and the machine froze.
  * when the system is about to run out of memory, with no grace: memory PSI
    "full" at 40% or more, or almost no RAM and swap left, for 4 s; or the
    kernel's OOM killer taking any other process. On 2026-12-02 the OOM killer
    spent 5 minutes killing the portal, PipeWire, dbus and the systemd user
    manager before the game, because the game's GPU memory (GTT) is not in its
    OOM score. `MONITOR_GUARD=0` disables this.
  * on a hang, meaning no frames, no log output and almost no CPU for
    `MONITOR_HANG_KILL_S` (180 s; 0 to disable).

  Every action is logged in `events.jsonl` with its reason, and a snapshot of
  the system is taken first.
* **Survives freezes.**
  * Each sample is one `write(2)` of one line, so nothing sits in a buffer.
  * Files are `fdatasync`ed every 10 s when calm, every 2 s under pressure and
    every sample when critical. The game's log and frame trace are synced too.
  * The sampler locks its memory and runs as its own user service, outside the
    game's cgroup.
  * At the next launch, a session still marked `RUNNING` from an earlier boot
    is recovered. That boot's journal is read for the game's scope (start,
    end, OOM kills naming it), plus the kernel and EarlyOOM messages and
    whether the boot shut down or just stopped. The result is analysed like
    any other session.
* **Adaptive detail.**
  * When pressure begins (RAM, swap-in, PSI, GTT at 90%, the sampler running
    late), a full snapshot is taken once per episode: meminfo, vmstat, buddyinfo,
    the game's status and threads, the cgroup's memory.stat, the top processes.
  * Durable syncs become more frequent at the same time.

## Files of a session (`local/sessions/<id>/`)

| file | what |
|---|---|
| `meta.json` | settings with overrides, effective env, exe hash, git state of the repo **and of the tree the exe was built from** (`repo.diff`, `source.diff`), Mesa/vkd3d/Proton versions and patch hashes, hardware, the system before launch, sysctls, EarlyOOM and journald setup, which metrics this machine supports |
| `telemetry.jsonl` | one line per second (deep: per 0.5 s), keys below |
| `events.jsonl` | sampler start/end (with its own overhead), pressure levels, snapshots, game failures, watchdog actions, kernel events |
| `kernel.jsonl` | every kernel and EarlyOOM journal line during the session |
| `game.log` | the game's whole output (what `local/run/*.log` used to be; those are now links here) |
| `frames.bin` | one 32-byte record per present (new binary; format in `crates/victory-gpu/src/frametrace.rs`, reader `frametrace.py`) |
| `snapshots/` | the detailed snapshots |
| `exit.json` | exit code |
| `recovered.json`, `recovered-kernel.jsonl` | for sessions finished after a reboot |
| `summary.json` | everything the analysis found, as data. Use this to compare |
| `report.md` | the same for people |

Telemetry keys. Memory values are in MiB. Rates are per second over the
interval. PSI values are the % of the interval stalled.

* `m`: avail, free, swapfree, shmem, anon, cached, dirty, wb, swapcached, sunrec
* `vm`: sin/sout (swap MiB/s), majf, pgf, scan_d/scan_k (direct/kswapd reclaim scans), steal, stall (allocstalls), ref_a/ref_f (refaults), cstall
* `psi`: ms/mf (memory some/full), is/if (io), cs (cpu), m10 (memory some avg10)
* `cpu`: u (total %), io (iowait %), c (per core %), f (per core MHz, every 2 s), tc (Tctl °C)
* `gpu` (dGPU, from gpu_metrics v1.3):
  * memory: vram, vis, gtt
  * activity: act (gfx %), umc (memory controller %), mm
  * power and temperature: pw (W), te/tj/tm (edge/junction/memory °C)
  * clocks: sclk/mclk (average MHz), sclk_now
  * limits and link: thr (throttle bits, see `probe.THROTTLE_BITS`), fan, lw/ls (PCIe width code, GT/s)
  * asleep: in runtime suspend
* `dsk` (the disk holding the repo and swap): r/w MiB/s, util %, aw (await ms)
* `g` (the game's scope):
  * cgroup: cg (memory.current), cgsw (swap), cpu (% of one core), mps/mpf (memory PSI), ev (memory events), stat (memory.stat, every 10 s)
  * the game process: rss/anon/shm/swap, majf, thr (thread count)
* `drm` (the game's DRM clients, from fdinfo): vram/gtt/cpu MiB, gfx/compute/dma engine busy %
* `thr` (every 5 s): the game's busiest threads, `[name, % of a core, count]`
* `sys` (every 15 s): busiest and biggest other processes
* `log`: b (log bytes), pres (presents), fps/draws (latest 5 s stats line), busy (card clock)
* `lag`: ms the sample was late (the system's responsiveness); `lvl`: 0 normal, 1 elevated, 2 critical

## Measured and inferred

The report keeps the two apart.

**Measured** values come from a counter or a timestamp:
* frame times from `frames.bin`
* the 5 s `stats:` lines VIctory always logs (fps, preparing, copy, GPU wait, draws, dropped draws, card-clock busy)
* `page residency:` counters
* kernel counters and journal lines

**Inferred** results are drawn from several measurements, and each gives its
evidence and a confidence:
* the bottleneck
* what dominated each stutter
* the outcome class
* recommendations

**Co-occurrence** is the share of stutter seconds that show a signal against
the share of gameplay seconds that do. It is a lead to follow, not a cause.

**Not measurable here:**
* PCIe traffic: there is no `pcie_bw` on Navi 22, and perf is paranoid=4.
* The TTM page pool and `amdgpu_pm_info`: debugfs is root-only.
* Generated frames: this binary has no frame generation. `VICTORY_FIDELITYFX_FRAMEGEN` and `VICTORY_LOD_SCALE` in run.conf are not read by it, and the launch warns about such knobs.
* Per-frame GPU time: the trace has the submitting thread's wait for the card, not GPU timestamps.

Some things affect what you see:
* Gameplay means presents with at least 150 draws. Menus and loading screens draw a handful.
* 1% low = 1000 / mean of the slowest 1% of frame times.
* The trace's counters are per-thread sums and can overlap.

## Comparing changes

`compare` lines up the summaries:
* It shows the settings and binaries that differ.
* It tests the frame-rate difference with a bootstrap interval over per-second
  trace samples (or 5 s windows).
* It warns when draws per frame differ by more than 25%, meaning a different
  scene.
* It also warns when sessions ended differently.

One session per setting cannot separate an effect from run-to-run variation.
Capture each setting about three times at the same place in the game.

## For coding agents

* Start from `summary.json`. Then read `report.md`, then the raw files.
  `python3 tools/monitor/analyze.py <session>` reruns the analysis.
* `meta.json:git.binary_source` names the tree the exe was built from. On this
  machine that is `local/experiments/reserve-6g/source`, a worktree with
  `CARD_KEPT_FOR_HOST = 6 GiB`. Its `source.diff` is the exact code that ran.
* Thread names in `cpu.threads` are mapped to the `.name(...)` call that
  creates them, in that tree.
* Crash signatures are normalized (`code@module+offset`, without the build
  hash), and `crash.signature_history` lists earlier sessions with the same
  signature and their settings.
* The monitor's cost is measured in every session: `monitor.overhead`. It was
  0.4% of one core (0.02% of the machine) and 17 MiB on this laptop. Add
  the journalctl follower's ~17 MiB.

## Files

| file | role |
|---|---|
| `vmon.py` | command line |
| `session.py` | begin/end, called by run.sh |
| `sampler.py` | the sampler and watchdog |
| `probe.py` | metric detection, snapshots |
| `analyze.py` | report and summary |
| `compare.py` | comparisons |
| `recover.py` | unfinished sessions |
| `frametrace.py` | `frames.bin` reader |
| `selftest.py` | `python3 tools/monitor/vmon.py selftest` runs everything against a fake game in a real scope: watchdog, analysis, recovery from the journal's previous boot |

`python3 tools/monitor/vmon.py bench 60` measures the sampler's cost on its own.
