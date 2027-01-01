<!-- Copyright (c) 2026-2027 The Nimbus Project. -->
<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Ring Buffers: Architecture, Setup, and Technical Background

Aetherion uses **three bounded ring buffers** — all licensed under
**AGPL-3.0-only** (dual-licensed option in `../LICENSING.md`) — to give
long-running AI desktop and device-use agents continuous lookback vision,
crash-safe bounded disk storage, and priority-preserving diagnostic archives.

## Why Static Recompilation Motivated This Design

In static recompilation runtimes, audio mixers, video decoders, and
deterministic input/frame logs routinely run for hours inside strict memory
budgets using **fixed-size circular buffers** with oldest-first overwrite,
preallocated slots, and decoupled producer/consumer pointers. That pattern
prevents unbounded heap growth and avoids stall-prone dynamic reallocation on
hot capture paths.

Applying the same bounded-ring discipline to computer-use and device-use MCP
servers addresses three failure modes common in long-running agent loops:

1. **RAM and `tmpfs` exhaustion:** Unbounded screenshots under `/tmp` (often
   memory-backed) eventually fill RAM and break tool writes. A disk-backed
   ring with atomic publishes and oldest-first eviction keeps total footprint
   capped indefinitely.
2. **Temporal blindness in frame-by-frame agents:** Requesting one screenshot
   after an action misses motion trajectories, animations, transient toasts,
   and timing errors. A rolling in-memory frame ring lets the agent pull a
   compact H.264 lookback clip (`live_clip`) or burst sheet *on demand*
   without saving continuous video to disk.
3. **Diagnostic loss under backpressure:** When capture producers outpace
   consumers, naive FIFO queues either block capture or drop critical error
   evidence. A priority-shedding archive drops low-priority metadata updates
   before dropping wake or mismatch captures.

---

## The Three Ring-Buffer Layers

### 1. In-Memory Rolling Frame Ring (`live_feed.py`)

Each active PipeWire window feed maintains a preallocated circular array
(`RawRing`) that holds recent RGB frame references for `burst_sheet` and
`live_clip` lookback encoding:

- **Fixed slot ring:** `RawRing(64)` preallocates 64 slots and wraps `head`
  and `count` modulo capacity. Evicted slots are overwritten with `None` so
  Pillow image buffers become immediately reclaimable.
- **Byte and time bounds:** `HISTORY_BYTE_LIMIT = 400_000_000` (400 MB,
  budgeted at 4 bytes/pixel for Pillow RGB row storage) and a `5000 ms`
  rolling horizon. Whichever cap hits first evicts the oldest entry.
- **Adaptive sampling interval:** Instead of abruptly truncating the 5-second
  window on high-resolution displays, `Feed.remember()` adapts the sampling
  interval between 85 ms (~11.8 Hz) and 200 ms (5 Hz):
  ```text
  history_interval_ms = max(85, min(200, int(5000 * frame_bytes / 400_000_000)))
  ```
- **On-demand H.264 lookback (`live_clip`):** Samples the rolling ring at
  wall-clock pacing (`fps` 4–20, `window_ms` 400–5000, `max_width` 128–960,
  even dimensions for `yuv420p`, capped at 100 encoded frames) and encodes via
  `ffmpeg` (`libx264 -preset ultrafast -crf 28 -movflags +faststart`).
- **Companion event rings:** `Watch.events` keeps `deque(maxlen=8)` matched
  event snapshots, and `Feed.stamps` keeps `deque(maxlen=512)` arrival
  timestamps for pacing diagnostics.

> **Concurrency note:** Unlike classic lock-free SPSC rings in C/Rust
> (see References below), Python's `RawRing` synchronizes readers and the
> background PipeWire thread with a condition lock (`self.cv`) because it
> coordinates multi-consumer snapshots (`burst_sheet`, `live_clip`, `metadata`)
> and generation invalidation on window resize/close. Preallocated slot reuse
> and separation of capture from encoding retain the memory-bounding benefit.

Cross-platform parity in Aetherion uses the same bounded rolling model:
Windows keeps a rolling history of 40 thumbnails (`480 px` max, `125 ms`
interval) plus the full latest frame; Android keeps a rolling `deque` of up to
40 decoded `screenrecord` frames (`>= 150 ms` spacing, `6.0 s` horizon).

### 2. Shared On-Disk Ring Cache (`../common/screen_cache.py`)

All drivers share a single persistent ring root on disk (never `/tmp` when
memory-backed):

- **Default root:** `$AETHERION_CACHE`, else `~/.cache/aetherion`.
- **Subdirectories:** `computer-use/` (desktop stills, clips, frame archive)
  and `device-use/` (Android captures and clips).
- **Default total cap:** `$AETHERION_CACHE_BYTES`, else `10_000_000_000`
  (10 GB) across **all** drivers sharing that root.
- **Cross-process locking & atomic publish:** Writers acquire an exclusive
  `fcntl.flock` lock on `<root>/.cache.lock`, evict the oldest regular files
  owned by the current UID (sorted by `st_mtime_ns`) until incoming bytes fit,
  write to `.<name>.part` with `O_CREAT | O_EXCL` (`0o600`), and atomically
  `replace()` into place.
- **Safe eviction filter:** Only `.webp`, `.png`, `.jpg`, `.jpeg`, `.mp4`, and
  `.webm` files are eligible for eviction. Lock files, indexes, and SQLite
  databases are never removed.
- **SSH clip relay (`../common/clip_relay.py`):** When `AETHERION_CU_INLINE_CLIP=1`,
  base64 `.mp4` payloads (`_clip_b64`) travel inside the existing MCP reply
  and are staged straight into the caller's local shared ring via
  `screen_cache.store()`.

### 3. Priority-Shedding SQLite Frame Archive (`frame_archive.py`)

Promoted observations (wake events, jobs, and visual mismatches) are written
asynchronously into quota-bounded subdirectories indexed by `frames.sqlite3`:

- **Bounded async queue:** `queue_limit = 12`, `queue_bytes = 64_000_000`.
- **Priority order (shed lowest first):**
  `still_index (0) < wake (1) < job (2) < mismatch (3)`.
  When the queue is full, lower-priority pending items are dropped so
  `mismatch` frames survive bursty capture intervals.
- **Independent category quotas inside the shared 10 GB budget:**
  - `wake`: `3_980_000_000` bytes (~3.98 GB)
  - `job` (includes `mismatch`): `1_980_000_000` bytes (~1.98 GB)
  - Remaining headroom holds live stills/clips plus SQLite index/journal
    overhead (`PRAGMA max_page_count=4096`).
- **Crash recovery & coordination:** Under `<archive>/.lock` (`flock`) plus
  `screen_cache.Lock()`, unindexed orphan `.webp`/`.part` files left by a
  killed process are purged, oldest rows are deleted alongside `os.unlink()`,
  and new images publish atomically via `.part` -> `os.replace()`.

---

## Setup and Configuration

### 1. Choose a disk-backed cache root

Confirm your cache location is on persistent disk rather than `tmpfs`:

```bash
df -T "${AETHERION_CACHE:-$HOME/.cache/aetherion}" 2>/dev/null || df -T "$HOME"
```

### 2. Configure limits via environment variables

Export before starting the MCP server (or pass in your MCP client config):

```bash
# Shared across all Aetherion drivers on this host:
export AETHERION_CACHE="$HOME/.cache/aetherion"
export AETHERION_CACHE_BYTES=4000000000   # e.g., 4 GB on a smaller disk

# Optional Linux driver overrides:
export AETHERION_CU_DIR="$AETHERION_CACHE/computer-use"
export AETHERION_CU_ARCHIVE_DIR="$AETHERION_CU_DIR/frame-archive"
export AETHERION_CU_INLINE_CLIP=1         # embed _clip_b64 for SSH relay
```

> **Note:** If you lower `AETHERION_CACHE_BYTES` below the default archive
> quotas (`wake` + `job` = 5.96 GB), pass smaller `quotas={...}` when
> constructing `Archive(...)` or keep `AETHERION_CACHE_BYTES >= 6_000_000_000`
> so the archive's independent quotas sit inside the shared ring cap.

### 3. Inspect live disk ring usage

```bash
python3 ../common/screen_cache.py usage
```

Example JSON output reports `root`, `limit_bytes`, `total_bytes`, and per-folder
totals under `folders`.

### 4. Inspect in-memory ring and archive health over MCP

- `latest_frame` / `live_clip` replies report `history_frames`,
  `history_bytes`, `history_interval_ms`, and `history_span_ms`.
- `frame_archive_stats` reports `queued`, `queued_bytes`, `active`, `dropped`,
  `written`, `archive_root`, and `file_quota_bytes`.

### 5. Verify ring rollover and H.264 clip encoding

```bash
cd linux
python3 -m unittest test_frame_archive.py test_general_19.py test_clip_relay.py -v
```

- `test_frame_archive.py` exercises sparse 10 GB quota rollover, SQLite index
  consistency, and priority backpressure shedding without allocating 10 GB.
- `test_general_19.py` encodes real odd-dimension moving frames from the live
  ring into an even-dimension H.264 `.mp4`, probes it with `ffprobe`, and
  checks `screen_cache.usage()`.
- `test_clip_relay.py` verifies inline `_clip_b64` staging and corrupt/disk-full
  error handling.

---

## Technical References

1. **Leslie Lamport (1977).** *Concurrent Reading and Writing.*
   Communications of the ACM, 20(11), 806–811.
   <https://lamport.azurewebsites.net/pubs/rd-wr.pdf>
   — Establishes single-writer, concurrent-reader correctness without mutual
   exclusion under atomic digit operations, forming the basis of wait-free
   single-producer/single-consumer (SPSC) circular buffers.

2. **Massimo Torquati (2010).** *Single-Producer/Single-Consumer Queues on
   Shared Cache Multi-Core Systems.* arXiv:1012.1824 [cs.DS] (University of Pisa
   TR-10-20). <https://arxiv.org/pdf/1012.1824>
   — Reviews Lamport's wait-free SPSC circular buffer, memory-ordering costs on
   weakly ordered architectures, and cache-efficient queue design for streaming
   pipelines.

3. **Martin Thompson, Dave Farley, Michael Barker, Patricia Gee, and Andrew
   Stewart (2011).** *Disruptor: High performance alternative to bounded queues
   for exchanging data between concurrent threads.* LMAX Technical Paper v1.0.
   <https://lmax-exchange.github.io/disruptor/files/Disruptor-1.0.pdf>
   — Motivates preallocated bounded ring buffers, cache-friendly contiguous
   slot reuse (eliminating allocation/GC churn), and separation of producer,
   consumer, and storage concerns.

4. **PipeWire SPA Utilities (`spa/utils/ringbuffer.h`, PipeWire 1.6.12).**
   *Ringbuffer API Reference.*
   <https://docs.pipewire.org/group__spa__ringbuffer.html>
   — Documents explicit monotonic read/write indices modulo buffer size, with
   signed available counts signaling underrun (`< 0`) and overrun (`> size`).

5. **Simon Himmelbauer.** *Building a Ringbuffer: Going in circles with V4L2
   and PipeWire.* Freedesktop / Indico presentation slides.
   <https://indico.freedesktop.org/event/14/contributions/609/attachments/418/595/ringbuffer.pdf>
   — Demonstrates a fixed-size GStreamer video ring buffer that evicts the
   oldest frame when full, emits buffers by timestamp on demand, and integrates
   with PipeWire DMA-BUF zero-copy pipelines (noting V4L2's default
   `VIDEO_MAX_FRAME = 32` pool cap).
