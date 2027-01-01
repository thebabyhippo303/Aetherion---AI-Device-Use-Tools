#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""gen_tools.py: write agent/tools.json and agent/SharedKeys.cs from linux/server.py and linux/agnostic.py.

Keeps identical tool names and argument shapes across Linux and Windows wherever Windows implements the same capability,
rewording GNOME / AT-SPI / PipeWire descriptions for Windows (DXGI, UI Automation, SendInput) and adding Windows-specific tools.
Rerun after the Linux table changes:  python3 gen_tools.py
"""
import copy
import json
import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LINUX = HERE.parent / "linux" / "server.py"
LINUX_DIR = str(LINUX.parent)

DROP = {"app_drag", "drag"}

DESCRIPTIONS = {
    "file_chooser": "Complete a focused Windows common file dialog. Open selects an existing file; save requires a new local path.",
    "save_image": "Choose Save image as from an attached app's native context menu and complete the Windows save dialog.",
    "image_at_point": "Copy the image link from the attached app's accessible context menu. Returns the new clipboard URL.",
    "inspect_ui": "Number visible controls from Windows UI Automation and OCR, with window pixels and a marked frame.",
    "list_windows": "List the Windows desktop's top-level windows with exact IDs (hex HWND), titles, process, bounds in desktop pixels, and the monitors. Does not change focus.",
    "attach_window": "Bind to a window without raising or restoring it. Optionally follow replacement windows and set the observation crop.",
    "app_screenshot": "Capture the attached window (and its own menus / dialogs). Uses PrintWindow if another window covers it; never raises it. Returns capture metadata for app_click.",
    "find": "Find visible text with Windows OCR, or use a screenshot region for scoped OCR. Results are in full desktop pixels.",
    "click_query": "Click the centre only if exactly one OCR result matches. Use a region to scope OCR to the intended window.",
    "click": "Click the real desktop at desktop pixel coordinates (SendInput). Left button by default.",
    "press_key": "Press a key or chord on the real desktop as scan codes, for example Return, ctrl+l, alt+Tab, super+r.",
    "type_text": "Type text as Unicode key events without silently claiming receipt. Optionally read back the focused, non-password field through UI Automation.",
    "scroll": "Scroll the real desktop with the mouse wheel. Units are wheel notches; positive dy scrolls down, positive dx right.",
    "open_feed": "Start an opt-in live feed of the attached window (DXGI desktop duplication, about 15 frames a second while the picture changes). Does not focus it.",
    "turn_state": "Read focus, visibility, deadline and optionally verify an application readiness cue by OCR, without sending input or refocusing.",
    "release_pointer_capture": "Hand focus to an explicit different window without sending Escape (also releases a cursor clip). Verifies the focus handoff, then detaches.",
    "pads": "Virtual Xbox 360 gamepads via the ViGEmBus driver (1-4 pads): live presses, holds, and releases across pads in one call. A command without 'P<n>' applies to every started pad. Commands are validated before dispatch (buttons A B X Y L1 Z L R SELECT START UP DOWN LEFT RIGHT, aliases LB RB BACK; hold 0.01-5 s) and logged to skill_calls.log and padK.log. Refused during configured quiet hours.",
    "read_popup": "Capture the attached window and its own popups (menus, owned dialogs). Return OCR labels and bounds in the capture's click coordinate space.",
}

NEW = {
    "launch_app": {
        "description": "Start a program in this machine's interactive desktop session (not the ssh session), like Win+R. Returns its process id and any new top-level windows. Refused during configured quiet hours.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["command"], "properties": {
            "command": {"type": "string", "minLength": 1, "description": "Executable path or name on PATH (e.g. notepad.exe)."},
            "args": {"type": "array", "maxItems": 32, "items": {"type": "string"}},
            "cwd": {"type": "string", "minLength": 1},
            "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Extra environment variables for the program (%VAR% expanded), e.g. a scratch LOCALAPPDATA."},
            "wait_window_ms": {"type": "integer", "minimum": 0, "maximum": 30000, "description": "Wait up to this long for a new window (default 5000)."}}},
    },
    "close_window": {
        "description": "Ask a window to close (WM_CLOSE, like its X button). Reports whether it closed and any new dialog it opened (for example a save prompt). Never forces a process to end.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["window_id"], "properties": {
            "window_id": {"type": "string"},
            "wait_ms": {"type": "integer", "minimum": 0, "maximum": 10000}}},
    },
    "guard_status": {
        "description": "Read this machine's quiet-hours guard status: machine name, local time, configured blocked hours, whether headed input/window/launch tools are allowed now, any temporary exception in force, and user idle time. Read-only.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
}

TEXT_RULE_KEYS_DROP = {"text_source"}


def strip(node):
    """Remove browser-specific and AT-SPI options from a schema, recursively."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            for key in ("browser",) + tuple(TEXT_RULE_KEYS_DROP):
                props.pop(key, None)
            if "required" in node:
                node["required"] = [r for r in node["required"] if r in props]
        for value in node.values():
            strip(value)
    elif isinstance(node, list):
        for value in node:
            strip(value)


def main():
    sys.argv = ["gen_tools"]
    if LINUX_DIR not in sys.path:
        sys.path.insert(0, LINUX_DIR)
    common_dir = str(HERE.parent / "common")
    if common_dir not in sys.path:
        sys.path.insert(0, common_dir)
    tools = copy.deepcopy(runpy.run_path(str(LINUX), run_name="aetherion_cu_table")["TOOLS"])
    payload = copy.deepcopy(runpy.run_path(str(LINUX.with_name("agnostic.py")), run_name="aetherion_agnostic")["SHARED_KEYS"])
    (HERE / "agent/SharedKeys.cs").write_text(
        "// Copyright (c) 2026-2027 The Nimbus Project.\n"
        "// SPDX-License-Identifier: AGPL-3.0-only\n"
        "// Generated by gen_tools.py from linux/agnostic.py SHARED_KEYS.\n"
        + "namespace AetherionWinCU { public static class SharedKeys { public const string Json = @\""
        + json.dumps(payload, separators=(",", ":")).replace('"', '""') + "\"; } }\n",
        encoding="utf-8",
    )
    assert "list_keys" in tools
    out = []
    for name, spec in tools.items():
        if name in DROP:
            continue
        spec = copy.deepcopy(spec)
        strip(spec["inputSchema"])
        if name in NEW:
            spec = copy.deepcopy(NEW[name])
        if name in DESCRIPTIONS:
            spec["description"] = DESCRIPTIONS[name]
        else:
            spec["description"] = (
                spec["description"]
                .replace("PipeWire", "DXGI")
                .replace("GNOME", "Windows")
                .replace("AT-SPI", "UI Automation")
                .replace(" Does not attach Marionette.", "")
            )
        out.append({"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]})
    for name, spec in NEW.items():
        if name not in tools:
            out.append({"name": name, **spec})
    for tool in out:
        props = tool["inputSchema"]["properties"]
        if "return_image" in props:
            image = tool["name"] in {"app_screenshot", "get_screenshot", "latest_frame", "burst_sheet"}
            props["return_image"] = {"type": "boolean", "default": image, "description": "Include an inline image; explicitly request it on text tools."}
        if tool["name"] in {
            "app_click", "click", "click_query", "move", "nudge_pointer", "press_key", "press_keys",
            "type_text", "hold_key", "repeat_key", "scroll", "act_and_observe", "release_pointer_capture",
            "launch_app", "close_window", "start_reflex", "update_live_job", "start_checked_chain",
            "input_sequence", "wait_for", "restore_window",
        }:
            tool["inputSchema"]["properties"].setdefault("yield_to_user", {"type": "boolean", "default": True})
        if tool["name"] in {"act_and_observe", "input_sequence", "press_keys"}:
            props = tool["inputSchema"]["properties"]
            props.setdefault("observe", {"type": "boolean"})
            props.setdefault("ignore_regions", {"type": "array", "items": {"type": "array", "minItems": 4, "maxItems": 4,
                "items": {"type": "integer", "minimum": 0}}})
    path = HERE / "agent" / "tools.json"
    path.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    print(f"{path}: {len(out)} tools")


if __name__ == "__main__":
    main()
