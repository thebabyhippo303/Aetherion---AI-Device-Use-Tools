# Aetherion Android driver

An MCP server on stdio that lets an MCP client see and drive an Android device: a phone, a handheld or the Android
emulator. It talks to the device with `adb` only; the driver installs nothing on the device.

Licensed under **AGPL-3.0-only**, with a commercial licence on request: see `../LICENSE` and `../LICENSING.md`.

## What it does

- Pictures of the screen; taps, double taps, long presses and swipes by picture pixel.
- Text recognition on the screen: find words, tap them, wait for them.
- Keys and pad buttons, key holds, plain ASCII typing.
- The device's own game pad (buttons, D-pad, sticks, analog triggers), and steerable pad jobs with stop rules, HUD bar
  meters and reflex reactions.
- A live feed decoded on the host, with sheets of recent frames.
- 1 to 4 extra virtual game pads for local multi-player.
- Device facts, opening an app, logcat or a log file, APK update, file push.

## Requirements

On the host:

- A Unix system (the picture cache uses `fcntl`) and Python 3 with Pillow (9.1 or newer) and NumPy.
- `adb`, from the Android platform tools.
- `tesseract`, for the text tools and text stop rules.
- `ffmpeg`, for the live feed.

On the device:

- Listed by `adb devices`: USB debugging on and the host authorised, or a running emulator.
- For `pad_info`, `pad` and pad jobs: a game pad input node that the adb shell can write.
- For `pads`: Android's `hid` command (`/system/bin/hid`).

## Start

```bash
python3 /path/to/aetherion/android/server.py
```

The server speaks MCP over stdio, one JSON-RPC message per line (`initialize`, `tools/list`, `tools/call`), and reports
the server name `android-device-use`. Keep the repository layout: it imports `screen_cache.py` from `../common`.

## Client configuration

```json
{
  "mcpServers": {
    "android-device-use": {
      "command": "python3",
      "args": ["/path/to/aetherion/android/server.py"],
      "env": { "AETHERION_ADB": "/path/to/platform-tools/adb" }
    }
  }
}
```

The `env` entry is only needed when `adb` is not found by the search below. With Claude Code:

```bash
claude mcp add -s user android-device-use -- python3 /path/to/aetherion/android/server.py
```

## Use

- With exactly one device connected it is chosen by itself; otherwise call `attach_device`.
- Every `x` / `y` is a pixel of the last picture returned for that device. Pictures are scaled so the long side is at
  most 1600, and the driver maps the pixel back to the device. Take a new picture after the screen changes.
- Live feed regions are in feed pixels (`open_feed` width, default 960).
- The tools marked "input options" below wait `settle_ms` (default 600; 2500 for `open_app`), optionally up to
  `wait_for_change_ms` for a change, then report `frame_changed` and return the new picture unless `return_image` is
  false.

## Tools

Arguments marked `*` are required.

| Tool | Arguments | What it does |
|---|---|---|
| `list_devices` | | Connected devices and emulators: serial, model, state |
| `attach_device` | `serial`* | Choose the device for later calls; returns its facts |
| `detach_device` | | Forget the chosen device, closing its feed and pad and stopping the pad job |
| `device_info` | | Model, Android version, chip, screen, battery, free space; the app in front and its version (`app`); `game_running` |
| `device_screenshot` | `region`, `return_image` | Picture of the screen, also saved to the picture cache |
| `tap` | `x`*, `y`*, input options | Tap |
| `double_tap` | `x`*, `y`*, input options | Two taps |
| `long_press` | `x`*, `y`*, `ms`, input options | Press and hold |
| `swipe` | `x1`*, `y1`*, `x2`*, `y2`*, `ms`, input options | Swipe |
| `find` | `query`*, `region` | Find words on the screen; returns centres. Sends no input |
| `tap_text` | `query`*, `index`, input options | Tap the words if there is exactly one match (or the one at `index`) |
| `read_visible_text` | `region`, `return_image` | Text on the screen |
| `press_key` | `key`*, input options | A pad button, a system key or an Android key name |
| `press_keys` | `keys`*, `gap_ms`, input options | Several keys one after another |
| `hold_key` | `key` or `keys`, `ms`, input options | Hold one key, or several together |
| `type_text` | `text`*, input options | Type plain ASCII into the focused field |
| `open_app` | `package`*, input options | Bring an app to the front |
| `wait_for` | `text`, `timeout_ms` | Wait for words, or without `text` for the screen to change |
| `app_log` | `file`, `lines`, `grep` | The end of logcat, or of the text file on the device named by `file` (absolute path) |
| `install_apk` | `path`*, `package` | `adb install -r`; returns the version of `package` (default: the app in front) before and after |
| `push_file` | `path`* | Copy a file from the host to the device's Download folder |
| `open_feed` | `width` | Start the live feed |
| `latest_frame` | `region`, `max_width`, `return_image`, `zoom` | The newest feed frame, with meter values |
| `burst_sheet` | `lookback_ms`, `layout`, `region` | A 2x2 or 3x2 sheet of recent feed frames |
| `close_feed` | | Stop the live feed |
| `set_meters` | `meters`* | Define HUD bars to be read as fill values from 0 to 1 |
| `pad_info` | | The device pad's input node, buttons, axes and current state |
| `pad` | `held`, `sticks`, `press`, `hold_ms`, `press_sticks`, `release_all`, `wait_ms`, `look`, `sequence` | Drive the device's own pad |
| `start_pad_job` | `actions`*, `held`, `sticks`, `interval_ms`, `max_duration_ms`, `stop`, `stop_any`, `pause_while`, `reactions`, `look` | Repeat pad actions until a stop rule, cancel or time limit |
| `update_pad_job` | `actions`, `held`, `sticks`, `interval_ms`, `reactions`, `look` | Steer the running job |
| `pad_job_status` | `look` | State of the job |
| `cancel_pad_job` | `look` | Stop the job and release everything |
| `pads` | `action`* (`start`, `press`, `status`, `stop`), `count`, `dir`, `commands` | Extra virtual pads `Aetherion Virtual Pad P1` to `P4`, with timestamped logs |
| `cache_usage` | | Size of the picture cache by folder |

## Ring buffers

- **Feed history (memory).** `open_feed` keeps the newest decoded frame and a ring of recent ones: at most one every
  0.15 s, at most 40, trimmed to the last 6 s as new frames arrive. `burst_sheet` takes the frames of the last
  `lookback_ms` (default 2000) from it. The device sends a frame only when its screen changes.
- **Picture cache (disk).** `device_screenshot` saves into `device-use/` under the cache root shared by the drivers. When
  a new picture would take the root over its limit, the oldest pictures under it are removed first. Set the place with
  `AETHERION_CACHE` and the size with `AETHERION_CACHE_BYTES`.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `AETHERION_ADB` | | The `adb` to use. Without it: `platform-tools/adb` under `ANDROID_SDK_ROOT`, `ANDROID_HOME`, `~/Android/Sdk`, then `adb` on `PATH` |
| `AETHERION_CACHE` | `~/.cache/aetherion` | Cache root |
| `AETHERION_CACHE_BYTES` | `10000000000` | Cache size limit |
| `AETHERION_DU_DIR` | `$AETHERION_CACHE/device-use` | Where screenshots are saved. A folder outside the cache root is never trimmed |

## Limits

- There is no multi-touch tool. A protected screen, or one that is off, may give no picture.
- Text recognition runs tesseract's default language, English.
- `app_log` leaves out lines that look like keys, tokens, secrets, URLs or IP addresses. It is a pattern filter, not a
  guarantee.
- `game_running` means only that the app in front has a process named `<package>:game`.

## Tests

No device is needed.

```bash
cd android
python3 -B -m unittest discover -p 'test_*.py'
```
