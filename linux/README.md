# Aetherion Linux Desktop Driver

Standalone, model-agnostic MCP server for observing and driving a Linux desktop
running GNOME on Wayland. It captures desktop or window-actor frames, performs
OCR and AT-SPI/pixel UI perception, maintains rolling PipeWire live feeds with
H.264 clip export, dispatches keyboard/pointer input via Mutter RemoteDesktop
and `ydotool`, and optionally manages virtual `/dev/uinput` gamepads.

Licensed under **AGPL-3.0-only** with a separate commercial license option;
see `../LICENSE` and `../LICENSING.md`.

## Features

- **No-focus observation:** `list_windows`, `app_screenshot`, `read_visible_text`,
  `inspect_ui`, `zoom_ui`, `read_popup`, `open_feed`, `latest_frame`,
  `burst_sheet`, `live_clip`, `watch`, `await_event`, and `turn_state` never
  steal focus or reorder windows.
- **Rolling H.264 clips (`live_clip`):** Encodes up to 5 seconds of buffered
  PipeWire history (`RawRing`, adaptive 85–200 ms cadence, 400 MB cap) into an
  even-dimension H.264 `.mp4` stored in the shared 10 GB disk ring cache
  (`../common/screen_cache.py`). See [RING-BUFFERS.md](RING-BUFFERS.md) for
  setup, tuning, the priority-shedding SQLite archive (`frame_archive.py`), and
  technical references. Set `AETHERION_CU_INLINE_CLIP=1` (enabled by
  `remote.py`) to relay clips back over SSH stdio via
  `../common/clip_relay.py`.
- **Precision input:** `click`, `app_click`, `click_ui`, `drag`, `scroll`,
  `nudge_pointer`, `type_text`, `press_key`, `press_keys`, `hold_key`,
  `repeat_key`, `input_sequence`, `broadcast_keys`, `act_and_observe`,
  `start_tracker`, `start_checked_chain`, and `start_reflex`.
- **Shared key contract:** `list_keys` publishes canonical key names, aliases,
  and chord syntax used across Aetherion desktop drivers.
- **Optional coordinate spaces:** Pass `space: "window_fraction"` (`0..1`) on
  supported tools to keep actions resolution-independent across display scales.
- **Human-takeover safety (`guard_status` / `yield_to_user`):** Queries Mutter's
  `IdleMonitor` and correlates against the driver's own sent timestamps, key
  repeat cadence, and passive pointer motion (`pointer_motion.py`). Enable
  per-call presence checks with `AETHERION_CU_PRESENCE=1`.
- **Virtual gamepads (`pads`):** Optional 1–4 Linux kernel gamepads via
  `/dev/uinput` (`mpad_backend.py`) with synchronized multi-pad barriers and
  timestamped logs (`skill_calls.log`, `padK.log`).

## Requirements

- Ubuntu Linux with GNOME on Wayland (**Shell extension tested on GNOME Shell 50**)
- System packages: `ydotool`, `tesseract-ocr`, `ffmpeg` (for `live_clip`),
  `python3-scipy`, `python3-numpy`, `python3-pil`, `python3-dbus`, `python3-gi`,
  `python3-gst-1.0` / PipeWire GStreamer plugins (for `open_feed` / `live_clip`)
- `sudo` once for `desktop/install.sh` (packages, `ydotoold` systemd unit, and
  optional headless virtual display service)

## Local Setup

Run on the Linux desktop host you want to observe and control:

```bash
./desktop/install.sh
```

For a headless machine with no physical monitor attached:

```bash
./desktop/install.sh --headless
```

This installs:
1. Required Debian/Ubuntu packages.
2. `aetherion-computer-use-input.service` running `ydotoold` on
   `/run/aetherion-computer-use/ydotool.sock` owned by the invoking user.
3. The GNOME Shell extension `aetherion-capture-orb@aetherion.local` (D-Bus
   bridge at `org.aetherion.ComputerUse`, `/org/aetherion/ComputerUse`, plus a
   subtle capture indicator).
4. Symlinks `~/.local/lib/aetherion-computer-use` -> this `linux/` folder and
   `~/.local/bin/aetherion-computer-use` -> `launcher.py`.

A newly installed GNOME Shell extension activates on the next desktop login
(`--relogin` restarts `gdm3` when automatic login is enabled).

## Remote Host Relay (SSH stdio)

Register `remote.sh` in any MCP client to control another Linux host without
opening extra ports:

```bash
./remote.sh user@example-host
```

`remote.py` forwards MCP JSON-RPC over SSH, sets
`AETHERION_CU_YDOTOOL_SOCKET`, `AETHERION_CU_CAPTURE_ORB=1`, and
`AETHERION_CU_INLINE_CLIP=1`, and stages inline `.mp4` clips into the local
cache via `../common/clip_relay.py`.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `AETHERION_CACHE` | `~/.cache/aetherion` | Shared disk ring cache root (read by `../common/screen_cache.py`) |
| `AETHERION_CACHE_BYTES` | `10000000000` | Shared cache byte limit across drivers |
| `AETHERION_CU_DIR` | `$AETHERION_CACHE/computer-use` | Override still/clip output directory |
| `AETHERION_CU_ARCHIVE_DIR` | `$AETHERION_CU_DIR/frame-archive` | Override async frame archive directory |
| `AETHERION_CU_YDOTOOL_SOCKET` | `/run/aetherion-computer-use/ydotool.sock` | Path to `ydotoold` socket |
| `AETHERION_CU_CAPTURE_ORB` | `1` | Set `0` to skip the capture indicator marker |
| `AETHERION_CU_INLINE_CLIP` | `0` | Set `1` to attach base64 `.mp4` bytes (`_clip_b64`) for SSH relay |
| `AETHERION_CU_PRESENCE` | `0` | Set `1` to enable per-call seat presence checks and `state.user` |
| `AETHERION_CU_LEGACY_IMAGES` | `0` | Set `1` to restore inline images on text-capable replies by default |
| `AETHERION_CU_SSH_NO_CONFIG` | `0` | Set `1` in `remote.py` to pass `-F /dev/null` to `ssh` |

## Optional Cursor Theme

`make_cursor.py` builds the `AetherionOrb` Xcursor theme under
`~/.local/share/icons/AetherionOrb` (requires `xcursorgen` and Pillow).

## Running Unit Tests

All unit tests run cleanly without sending live desktop input:

```bash
cd linux
python3 -m unittest discover -p 'test_*.py'
```

To also run the presence-yield test:

```bash
AETHERION_CU_PRESENCE=1 python3 -m unittest test_agnostic.py
```

## Notes

- **Human takeover:** `org.gnome.Mutter.IdleMonitor` reports seat idle time, not
  event origin. During repeating key holds, `agnostic.py` tracks sent
  timestamps, repeat cadence, and passive pointer motion; if the idle service
  is unavailable, `guard_status` fails closed (`active: true`).
- **Scope:** Standalone Linux driver only; browser WebDriver DOM bindings are
  not bundled. `inspect_ui` combines AT-SPI, Tesseract OCR, and visual contour
  detection.
