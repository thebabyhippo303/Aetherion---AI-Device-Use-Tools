# Aetherion Windows Desktop Driver

Dual-licensed under **GNU AGPL-3.0-only** or a **Commercial License** (see [`../LICENSE`](../LICENSE) and [`../LICENSING.md`](../LICENSING.md)).

Native Windows desktop computer-use MCP server compiled directly on the Windows host using the built-in .NET Framework 4 C# compiler (`csc.exe`) — **zero external runtime packages, zero WebDriver, zero admin rights at runtime**.

## Capabilities

- **Focus-free capture & live streaming:** DXGI Desktop Duplication (~15 FPS on change) and `PrintWindow` fallback for covered windows, without stealing window focus.
- **Rolling H.264 video perception (`live_clip`):** Encodes the recent in-memory frame history ring (400–5,000 ms, 4–20 FPS, default 10 FPS) into a compact H.264 `.mp4` via `ffmpeg.exe` (`libx264`), automatically staged over the existing MCP stdio channel for remote clients via `../common/clip_relay.py`.
- **Real OS input & safety invariants:** Scan-code `SendInput`, chained `input_sequence`, stale-frame `live_guard`, before/after masked proof strips (`act_and_observe`), Windows UI Automation + native `Windows.Media.Ocr`, optional per-call human presence yielding (`"presence": true` in `config.json`), visible active-control orb/cursor indicator (`OrbOverlay.cs`), and optional `headed_block` quiet hours with client-side temporary overrides (`wincu_exception.py`).
- **Virtual gamepads (`pads`):** Optional 1–4 virtual Xbox 360 controllers via ViGEmBus with XInput readiness probing and deterministic per-pad logs.
- **Shared agnostic MCP tool table:** `gen_tools.py` derives `agent/tools.json` and `agent/SharedKeys.cs` directly from `../linux/server.py` and `../linux/agnostic.py` so Linux and Windows expose the same tool names, key aliases, fractional coordinates, and reply shapes.

## Ring Buffers & Bounded Storage Setup

Aetherion uses two complementary bounded ring buffers on Windows (adapted from fixed-budget streaming capture designs developed during static recompilation testing):

1. **Disk Screenshot & Clip Ring (`Desktop.cs` `Ring`):**
   - Stores stills and encoded `.mp4` clips under `%LOCALAPPDATA%\aetherion-screens\computer-use` (override with `AETHERION_CACHE`).
   - Enforces a hard **10 GB storage cap** (`AETHERION_CACHE_BYTES`, default `10000000000` bytes) with **oldest-first FIFO eviction** across `computer-use` and `device-use` directories so continuous multi-hour agent runs never exhaust disk or memory-backed temp mounts.
   - Enforces a **10 GB minimum free-disk safety floor** (`AETHERION_MIN_FREE_BYTES`, default `10000000000` bytes): writes refuse cleanly before starving the host OS or active build workspaces.
2. **In-Memory Rolling Frame-History Ring (`Live.cs` `Feed.History` -> `Video.cs` `Clip`):**
   - Maintains a fixed-window rolling ring of timestamped window thumbnails (`480 px` thumbnails sampled at `125 ms` cadence plus the latest full-resolution frame) inside the live DXGI feed.
   - When an agent calls `live_clip` (or requests `clip` on `wait_for` / `await_event` / `live_job_status`), `Video.Clip` resamples the rolling ring at exact wall-clock pacing into a compact H.264 `.mp4` (`libx264 -preset ultrafast -crf 28 -pix_fmt yuv420p -movflags +faststart`) with generation checks that reject stale feeds immediately.

### Configuring Ring Limits (Optional Environment Variables)

```powershell
# Custom ring directory, 4 GB cap, 15 GB minimum free-disk floor
[Environment]::SetEnvironmentVariable("AETHERION_CACHE", "D:\aetherion-cache", "User")
[Environment]::SetEnvironmentVariable("AETHERION_CACHE_BYTES", "4000000000", "User")
[Environment]::SetEnvironmentVariable("AETHERION_MIN_FREE_BYTES", "15000000000", "User")
```

## Installation

### From a Linux/macOS Client Over SSH

```bash
./install.sh user@windows-host desktop
# Optional quiet hours (read-only allowed anytime; input/launches blocked during listed local intervals):
./install.sh user@shared-pc workstation "09:00-17:00"
```

`install.sh` copies `agent/*.cs`, `agent/tools.json`, `agent/build.ps1`, and `agent/relay.ps1` to `%LOCALAPPDATA%\AetherionWinCU\src`, compiles `AetherionWinCU.exe` and `AetherionWinCU-agent.exe` using Windows' built-in `.NET Framework 4` `csc.exe`, registers the non-elevated interactive logon task `AetherionWinCU-Agent`, runs `AetherionWinCU.exe selftest`, and starts the agent in the user's interactive desktop session.

### Directly on Windows (Local PowerShell)

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\agent\build.ps1 -Machine desktop
```

### Registering as a Remote MCP Server

Point any MCP client (OpenCode, Claude Code, Gemini CLI, or Aetherion's `../runner/`) at `remote.py`:

```json
{
  "windows-desktop": {
    "command": ["python3", "/path/to/Aetherion/windows/remote.py", "user@windows-host"]
  }
}
```

Quick CLI smoke check:

```bash
python3 wincu_client.py user@windows-host guard_status '{}'
python3 wincu_client.py user@windows-host list_windows '{}'
```

## Side-by-Side Development Testing

To test changes without touching a running installation, copy `agent/*.cs`, `agent/tools.json`, `agent/relay.ps1`, `scratch-selftest.ps1`, and `dev_run.ps1` into `%LOCALAPPDATA%\AetherionWinCU-dev` and run `.\dev_run.ps1` (stop and remove with `.\dev_run.ps1 -Stop`).

## Tests

```bash
# Client-side relay, quiet-hours exception, clip-staging, and tool-table parity tests (no Windows host required):
python3 test_wincu.py

# Windows host self-tests (keys, OCR, quiet hours, frame diffs, tracker, H.264 clip encode, disk ring eviction):
& "$env:LOCALAPPDATA\AetherionWinCU\AetherionWinCU.exe" selftest
```

## Removal

```powershell
Unregister-ScheduledTask -TaskName "AetherionWinCU-Agent" -Confirm:$false
Get-Process -Name "AetherionWinCU-agent","AetherionWinCU" -ErrorAction SilentlyContinue | Stop-Process -Force
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\AetherionWinCU", "$env:LOCALAPPDATA\aetherion-screens"
```
