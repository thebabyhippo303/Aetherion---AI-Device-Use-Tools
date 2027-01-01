<!-- Copyright (c) 2026-2027 The Nimbus Project. -->
<!-- SPDX-License-Identifier: AGPL-3.0-only -->
<p align="center">
  <img src="../assets/aetherion-banner.png" alt="Aetherion (Αἰθήρ) — Model-Agnostic Multi-OS Device-Use MCP Architecture" width="100%" />
</p>

# Aetherion: Model-Agnostic Multi-OS Device-Use MCP Architecture with Bounded Rolling Ring Buffers and On-Demand H.264 Video Perception

**The Nimbus Project**  
*January 1, 2027 · Dual-Licensed: GNU AGPL-3.0-only or Commercial License*  
*Repository:* `https://github.com/thebabyhippo303/Aetherion---AI-Device-Use-Tools`

---

## Abstract

Interactive computer-use and device-use agents are commonly built around slow, vendor-locked cloud browsers or single-frame screenshot loops operating at `0.25–0.5 Hz`. Prior empirical multi-agent studies on real desktop hardware (*Musuhi*, Nov–Dec 2026) demonstrated that `0.25–0.5 Hz` still-frame perception fails systematically whenever environments evolve faster than a single request-response cycle, pinpointing `~5–10 Hz` as the effective visual bandwidth required to close control loops on `60 Hz` interactive applications, while exposing long-horizon systems failure modes including memory-backed `/tmp` exhaustion, stale-frame misclicks, and focus collisions with local users.

We present **Aetherion**, a dual-licensed (`AGPL-3.0-only` or Commercial) model-agnostic suite of native Model Context Protocol (MCP) device-use servers for **Linux** (56 tools, GNOME/Wayland + PipeWire + `ydotool`), **Windows** (54 tools, zero-dependency `.NET Framework 4` native C# agent using DXGI Desktop Duplication, `PrintWindow`, `SendInput`, UI Automation, and `Windows.Media.Ocr`), and **Android** (34 tools, host-only `adb` with zero device-side app installation), unified by a generic SSH stdio relay and an open-weight multimodal runner. At the core of Aetherion is a **three-layer bounded ring-buffer architecture** adapted from fixed-budget circular buffers used in static console recompilation runtimes: (1) an in-memory rolling frame ring (`RawRing(64)`, `400 MB` cap, adaptive `85–200 ms` cadence yielding `5.0–11.8 Hz` from VGA to 4K UHD) feeding on-demand `live_clip` H.264 (`libx264`) video perception for video-native models and `2×2`/`3×2` `burst_sheet` grids for image-only models; (2) a shared cross-process on-disk ring cache (`10 GB` FIFO cap with `flock`/atomic publish and a `10 GB` Windows minimum free-space safety floor); and (3) a priority-shedding SQLite diagnostic archive preserving mismatch evidence under backpressure. Across real Linux Wayland, Windows 11, and Snapdragon 865 / Android 13 hardware plus the standalone Python-stdlib open-weight runner, Aetherion passes **304 unique automated tests (`0` failures)**, real hardware OCR, real H.264 MP4 clip encoding, sub-millisecond (`0.34 ms`) synchronized multi-controller virtual gamepad dispatch, and a live local open-weight run (local 9B `Q6_K` Qwen under `llama.cpp` driving a physical Android 13 handheld end-to-end in 12 tool calls).

---

## 1. Introduction

Operating real desktop and mobile software through multimodal language models imposes systems constraints fundamentally distinct from headless DOM automation. Real applications span native Wayland compositors, DirectX/Vulkan graphics windows, modal file dialogs, multi-monitor DPI scaling, and mobile handheld screens where browser-only automation (WebDriver, CDP, Playwright) does not apply.

Three structural failure modes dominate conventional screenshot-loop agents:

1. **Visuomotor Bandwidth Collapse:** Single-frame request-response loops yield `0.25–0.5 Hz` effective observation rates, missing motion trajectories, transient toasts, and timing windows in `60 Hz` interactive applications [1].
2. **Unbounded Storage & Memory Exhaustion:** Saving full-resolution screenshots into memory-backed temporary filesystems (`/tmp`) exhausts host RAM during multi-hour sessions, while naive in-memory capture buffers trigger garbage-collection stalls.
3. **Unsafe Actuation & Vendor Lock-In:** Tightly coupling desktop capture to one proprietary model vendor prevents open-weight and cross-lab multimodal models from operating local hardware, while unguarded clicks cause stale-frame errors, hidden-window misclicks, and focus fights with local users.

**Aetherion** resolves these constraints by pairing a shared, model-agnostic MCP contract across Linux, Windows, and Android with a **three-layer bounded ring-buffer stack**, on-demand H.264 lookback clips (`live_clip`), stale-frame input guards (`live_guard`), masked before/after visual proof strips, local closed-loop event/reflex watchers, and opt-in human-presence takeover yielding.

![Aetherion Model-Agnostic Multi-OS MCP Architecture](figures/fig1_aetherion_architecture.png)

---

## 2. Unified Multi-OS Agnostic MCP Architecture

Rather than exposing divergent platform-specific schemas, Aetherion enforces one shared tool table, coordinate convention, key-alias grammar, and reply structure across desktop operating systems (derived programmatically from `linux/server.py` and `linux/agnostic.py` via `windows/gen_tools.py`):

- **Linux Desktop Driver (`linux/`, 56 tools):** Runs on GNOME/Wayland using focus-free compositor window-actor capture, PipeWire live video streams, virtual HID input via `ydotool` (`/run/aetherion-computer-use/ydotool.sock`), AT-SPI accessibility inspection, Tesseract OCR, Mutter `IdleMonitor` presence detection, and optional `uinput` virtual gamepads (`Aetherion Virtual Pad P1..PN`).
- **Windows Desktop Driver (`windows/`, 54 tools):** Compiles directly on the Windows host with zero external runtime dependencies using the built-in `.NET Framework 4` `csc.exe` compiler into two native x64 binaries (`AetherionWinCU.exe` and `AetherionWinCU-agent.exe`). The agent runs un-elevated inside the user's interactive desktop session (via a logon scheduled task) serving per-user named pipes; an SSH PowerShell/Python stdio relay (`remote.py` + `relay.ps1`) bridges remote clients across LAN with automatic reconnect and inline clip staging. Capture uses DXGI Desktop Duplication (~15 FPS on change) with `PrintWindow` fallback for covered windows; input uses scan-code `SendInput`; UI inspection combines Windows UI Automation with native `Windows.Media.Ocr`; optional virtual Xbox 360 pads use ViGEmBus with delta-probed XInput slot verification.
- **Android Device Driver (`android/`, 34 tools):** Operates phones, handhelds, and emulators strictly from the host over `adb` with zero device-side APK installation. Live feeds decode `adb exec-out screenrecord --output-format=h264` through host `ffmpeg` into a rolling frame ring; text tools use Tesseract OCR; gamepad tools support both the device's own input node (steerable pad jobs with HUD meter thresholds and reflex reactions) and 1–4 extra virtual UHID gamepads via `/system/bin/hid`.

Every desktop input call supports `pixel` or `window_fraction` coordinates, explicit single-window attachment (`attach_window`) without raising focus on reads, chained multi-step `input_sequence` with continuous key holds across step boundaries, `act_and_observe` masked before/after visual diff strips, and `broadcast_keys` across up to 8 windows.

---

## 3. Three-Layer Bounded Ring-Buffer Architecture

In static console recompilation runtimes, audio mixers, video decoders, and deterministic frame/input recorders sustain hours of `60 Hz` operation inside strict memory budgets by relying on **preallocated fixed-size circular buffers** with oldest-first overwrite and decoupled producer/consumer indexing [2–6]. Aetherion translates that exact discipline into a three-layer ring-buffer stack spanning RAM, shared persistent disk, and diagnostic SQLite storage (see also [`../linux/RING-BUFFERS.md`](../linux/RING-BUFFERS.md)).

![Three-Layer Bounded Ring-Buffer Architecture](figures/fig2_three_layer_ring_buffers.png)

### 3.1 Layer 1: In-Memory Rolling Frame Ring

On Linux (`linux/live_feed.py`), each active PipeWire window feed maintains a preallocated 64-slot circular array (`RawRing(64)`) bounded jointly by a `400 MB` byte budget (`4 B/px` RGB storage) and a `5,000 ms` rolling horizon. Evicted slots are overwritten with `None` immediately so frame buffers remain reclaimable. Rather than truncating the 5-second lookback on high-DPI displays, `Feed.remember()` adapts its capture sampling interval dynamically:

```text
history_interval_ms = max(85, min(200, int(5000 * frame_bytes / 400_000_000)))
```

This guarantees **11.8 Hz** (`85 ms`) at VGA/720p, **9.7 Hz** (`103 ms`) at 1080p, **5.4 Hz** (`184 ms`) at 1440p, and **5.0 Hz** (`200 ms`) at `2880×1620` and 4K UHD — keeping effective capture continuously inside the `5–10 Hz` visuomotor band while enforcing the hard `400 MB` cap (where the byte cap shortens the rolling horizon to `~4.0 s` at `2880×1620` and `~2.2 s` at `4K UHD` once the `200 ms` cadence ceiling is reached).

Windows (`windows/agent/Live.cs`) maintains an equivalent rolling ring of up to 40 scaled thumbnails (`480 px` max width at `125 ms` cadence) plus the latest full-resolution frame; Android (`android/pad_feed.py`) maintains a rolling `deque` of up to 40 decoded `screenrecord` frames (`>= 150 ms` spacing, `6.0 s` horizon).

### 3.2 Layer 2: Shared Cross-Process On-Disk Ring Cache

All drivers write stills and clips to a single persistent disk root (`$AETHERION_CACHE`, default `~/.cache/aetherion` on Unix and `%LOCALAPPDATA%\aetherion-screens` on Windows — never memory-backed `/tmp`) split into `computer-use/` and `device-use/` subdirectories under one global `10 GB` cap (`AETHERION_CACHE_BYTES`). On Unix (`common/screen_cache.py`), writers acquire an exclusive `fcntl.flock` on `.cache.lock`, evict the oldest UID-owned media files (`.webp`, `.png`, `.jpg`, `.mp4`, `.webm` sorted by `st_mtime_ns`) until incoming bytes fit, write to `.<name>.part` (`0o600`, `O_CREAT|O_EXCL`), and atomically `os.replace()` into place. On Windows (`windows/agent/Desktop.cs` `Ring`), an additional **`10 GB` minimum free-disk safety floor** (`AETHERION_MIN_FREE_BYTES`) refuses new writes before host storage can be starved.

For remote SSH sessions, `common/clip_relay.py` intercepts inline base64 `_clip_b64` payloads inside the existing MCP JSON-RPC response (avoiding a second SSH connection and bypassing JSON deserialization on ordinary screenshot replies) and stages each MP4 directly into the caller's local shared disk ring.

### 3.3 Layer 3: Priority-Shedding SQLite Frame Archive

On Linux (`linux/frame_archive.py`), promoted observations flow through a bounded async queue (`12` items / `64 MB`) into quota-bounded subdirectories indexed by `frames.sqlite3` (`PRAGMA max_page_count=4096`). Under bursty backpressure, pending writes shed strictly by priority:

```text
still_index (0) < wake (1) < job (2) < mismatch (3)
```

guaranteeing that failure/mismatch captures survive saturation. Independent quotas (`3.98 GB` for `wake`; `1.98 GB` for `job` + `mismatch`) sit inside the shared `10 GB` ring, with crash-safe orphan `.part`/`.webp` cleanup on startup.

---

## 4. On-Demand H.264 Perception & Guarded Control

Instead of streaming continuous video to a single vendor's cloud server, Aetherion keeps capture 100% local and generates compact perception payloads *on demand*:

- **Video-Native Models (`live_clip`):** Resamples the Layer-1 rolling ring at exact wall-clock pacing (`4–20 FPS`, default `10 FPS`; `400–5,000 ms` lookback, default `3,500 ms`; max `100` frames; even dimensions for `yuv420p`) through `ffmpeg` (`libx264 -preset ultrafast -crf 28 -movflags +faststart`). Generation counters invalidate clips if the window closes or resizes mid-encode.
- **Vision-Only Multimodal Models (`burst_sheet`):** Composes `2×2` or `3×2` chronological contact sheets directly from the same rolling ring with zero extra capture overhead.
- **Local Closed-Loop Execution:** `watch`/`await_event` wait locally without polling; `live_guard` aborts input if frame sequence, generation, age, or region stability drifted; `start_tracker`, `start_reflex`, and `start_checked_chain` execute sub-second color/edge tracking and reflex rules locally on the host.

![Adaptive In-Memory Ring Cadence and Cross-Platform Verification Matrix](figures/fig3_perception_and_verification.png)

---

## 5. Safety Invariants, Governance & Dual Licensing

Every Aetherion driver separates observation from actuation and embeds explicit local-user boundaries:

1. **Focus-Free Observation & Scoped Attachment:** Window enumeration, `attach_window`, `app_screenshot`, OCR, and live feeds never raise or steal focus; desktop-global clicks are refused while attached to a single window.
2. **Human-Presence Yielding & Visual Control Cue:** Opt-in per-call presence checking (`AETHERION_CU_PRESENCE=1` on Linux; `"presence": true` on Windows) tracks real user input via Mutter `IdleMonitor` and Win32 `GetLastInputInfo` (`IdleBook`, `5 s` threshold) and yields immediately (`user_active`) while releasing all held keys. During active input, `AetherionOrb` renders a visible cursor/orb cue on both Linux and Windows.
3. **Quiet-Hours Guard:** Windows hosts can enforce local `headed_block` intervals where read-only observation runs anytime while input/launches require an explicit, logged, time-bounded (`<= 24 h`) client-side exception (`wincu_exception.py`).
4. **Dual Licensing (`AGPL-3.0-only` + Commercial):** All source files, ring-buffer modules, and documentation ship under `AGPL-3.0-only` (closing network-service disclosure loopholes under AGPL Section 13) with an optional commercial license (`LICENSING.md`) and contributor license agreement (`CLA.md`).

---

## 6. Universal Open-Weight & Multimodal Runner (`runner/`)

To remove single-vendor lock-in, `runner/` provides a zero-dependency Python standard-library MCP-to-OpenAI-chat-completions bridge compatible with local open-weight servers (`vLLM`, `llama.cpp` with `--jinja`, `Ollama`) and hosted OpenAI-compatible APIs:

- **Adaptive Video & Frame Routing:** With `--video`, desktop `live_clip` H.264 payloads are attached as `video_url` data URIs (keeping the newest clip in context) for video-native models; without `--video`, `ffmpeg` extracts `--clip-frames` (default `4`) evenly spaced frames as `image_url` data URIs so image-only open-weight multimodal models still perceive motion.
- **Bounded Visual Context & Tool Filtering:** Only the newest `--keep-images` (default `4`) images remain in conversation history (older images are replaced with concise placeholders), while `--tools`/`--exclude-tools` narrow desktop (~90K chars) or Android (~25K chars) tool schemas to fit smaller local context windows and reject unoffered tool calls before they reach the driver.
- **Credential Isolation & Safe Teardown:** API keys are read strictly from environment variables (`AETHERION_API_KEY`), stripped from the child driver's environment, redacted from runner output, and never forwarded across HTTP redirects (`_NoRedirect`). On exit or `SIGINT`/`SIGTERM`/`SIGHUP`, active virtual pads (`pad`, `start_pad_job`, `pads`) are automatically released before closing the driver.

---

## 7. Real-Hardware Verification & Benchmarks

| Component | Hardware / Environment Verified | Tools | Tests Passing | Verification Summary |
|---|---|---:|---:|---|
| **Linux** (`linux/`) | AMD Ryzen 5825U, Ubuntu / GNOME 50.1 Wayland | 56 | **119 / 119** *(incl. 35 presence)* | Real `ffmpeg`/`ffprobe` H.264 `live_clip`, sparse 10 GB ring rollover, Wayland `get_screenshot` (`2560×1440` @ 1.25×), `guard_status` (Mutter), read-only checkout tests |
| **Windows** (`windows/`) | Windows 11 x64, RTX 5070 desktop | 54 | **142 / 142** (`126` host + `16` relay) | Native `.NET 4` `csc.exe` compile (`0` warnings), 126/126 `selftest` (real `Windows.Media.Ocr`, real `ffmpeg.exe libx264` MP4 + `_clip_b64` staging, 10 GB ring + `MinFree`, ViGEmBus XInput), live SSH MCP (`2560×1440` @ 150%) |
| **Android** (`android/`) | Snapdragon 865 / Adreno 650, Android 13 (`1920×1080`) | 34 | **17 / 17** | Live Settings launch, Tesseract OCR, swipe, 77-frame H.264 `screenrecord` ring + `2×2` `burst_sheet`, 2-pad UHID (`event10/11`, `0.34 ms` sync), shared disk ring, `logcat` |
| **Runner** (`runner/`) | Python 3 stdlib + local `llama.cpp` (Qwen 9B `Q6_K`, RTX 5070) → Android 13 handheld | — | **26 / 26** | `--video`/`--clip-frames`, sliding `--keep-images`, `_NoRedirect` & key redaction, `SIGINT` pad release; **live open-weight proof:** 12 calls (`7/34` tools) navigated Settings → About and read `Android 13` |

**Stated Limitations:** On Linux, replacing a running GNOME Shell extension requires a session relogin; consequently, live Wayland actor-attach and PipeWire `open_feed` verification used the existing installed GNOME session while all 119 unique unit/presence/H.264-clip tests and full-screen Wayland capture ran directly on the renamed Aetherion server. On Android, touch automation is single-touch, there is no video-clip export tool, and protected or asleep screens may return blank captures. In `runner/`, live open-weight model execution on real hardware was demonstrated on one straightforward Settings navigation and version-readout task (12 tool calls on Android 13 via local Qwen 9B `Q6_K`, which initially swiped out of bounds until the driver's error message named the picture dimensions, after which the model self-corrected cleanly); broader multi-step desktop benchmarks remain future work, tool text history grows without pruning, and endpoints must support structured `tool_calls` plus `user` image messages after `tool` messages.

---

## 8. Conclusion

Aetherion demonstrates that high-bandwidth, model-agnostic device control does not require proprietary cloud browsers or vendor-locked WebRTC pipelines. By combining uniform Linux, Windows, and Android MCP drivers with a three-layer bounded ring-buffer stack inherited from static recompilation runtimes and on-demand H.264 video perception, Aetherion enables any frontier or open-weight multimodal model to observe and operate real local hardware cleanly, safely, and indefinitely within fixed memory and storage budgets.

---

## References

1. Animorph Allocations Lab (2026). *Musuhi: Emergent Social, Epistemic, and Creative Behaviors in Multi-Agent Frontier Models Across Real-Time Action, Secret Deletion Stakes, Open Worlds, and Live Adversarial Sabotage*. Technical Monograph, Nov–Dec 2026.
2. Lamport, L. (1977). *Concurrent Reading and Writing*. Communications of the ACM, 20(11), 806–811.
3. Torquati, M. (2010). *Single-Producer/Single-Consumer Queues on Shared Cache Multi-Core Systems*. arXiv:1012.1824 [cs.DS], University of Pisa TR-10-20.
4. Thompson, M., Farley, D., Barker, M., Gee, P., & Stewart, A. (2011). *Disruptor: High Performance Alternative to Bounded Queues for Exchanging Data Between Concurrent Threads*. LMAX Technical Paper v1.0.
5. PipeWire Project (2026). *SPA Ringbuffer Utilities (`spa/utils/ringbuffer.h`)*. PipeWire 1.6.12 API Reference.
6. Himmelbauer, S. *Building a Ringbuffer: Going in Circles with V4L2 and PipeWire*. Freedesktop / Indico Slides.
