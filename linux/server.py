#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Aetherion Linux desktop computer-use MCP server.

Captures the real GNOME/Wayland desktop (or individual window actors via the
companion Shell extension) and sends compositor keyboard and pointer input
through Mutter RemoteDesktop and ydotool. Screenshot pixels are passed
directly to Mutter's absolute pointer interface so HiDPI scaling stays exact.
"""

import base64
import ipaddress
import json
import io
import math
import fcntl
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import threading
import traceback
from pathlib import Path
from urllib.parse import unquote, urlsplit

import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib, Gio
from PIL import Image, ImageChops, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
import perception as ui
import live_feed as live
import tracker
import agnostic
import pads   # optional 1-4 virtual kernel gamepads via /dev/uinput (mpad_backend.py)
import pointer_motion
from frame_archive import Archive
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
import screen_cache   # shared disk ring cache across desktop and device drivers

DBusGMainLoop(set_as_default=True)

# Store captures on disk under the shared cache root (computer-use/) with
# oldest-first eviction so tmpfs is never exhausted.
SHOT_DIR = Path(os.environ.get("AETHERION_CU_DIR") or screen_cache.ROOT / "computer-use")
SHOT_LIMIT_BYTES = screen_cache.LIMIT
SHOT_NAME = re.compile(r"(?:desktop|clip)-aetherioncu[0-9]+\.(?:jpg|webp|mp4)")
ARCHIVE = Archive(Path(os.environ.get("AETHERION_CU_ARCHIVE_DIR", str(SHOT_DIR / "frame-archive"))))


def store_screenshot(directory, name, data, limit=SHOT_LIMIT_BYTES):
    """Reserve space oldest-first before publishing a new capture."""
    if len(data) > limit:
        raise ValueError("screenshot exceeds the cache size limit")
    if not SHOT_NAME.fullmatch(name):
        raise ValueError("invalid managed screenshot name")
    if Path(directory) == SHOT_DIR and SHOT_DIR.parent == screen_cache.ROOT and limit == SHOT_LIMIT_BYTES:
        return screen_cache.store(SHOT_DIR.name, name, data)   # the shared ring: eviction counts both drivers' pictures
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".screenshot-cache.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        out = directory / name
        if out.exists() or out.is_symlink():
            raise FileExistsError(out)
        entries = []
        total = len(data)
        for path in directory.iterdir():
            if not SHOT_NAME.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                entries.append((info.st_mtime_ns, path.name, info.st_size))
                total += info.st_size
        for _, old_name, size in sorted(entries):
            if total <= limit:
                break
            (directory / old_name).unlink(missing_ok=True)
            total -= size
        pending = out.with_suffix(".part")
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            pending.replace(out)
        finally:
            pending.unlink(missing_ok=True)
        return out
BUS_NAME = "org.gnome.Mutter.RemoteDesktop"
BUS_PATH = "/org/gnome/Mutter/RemoteDesktop"
SESSION_IFACE = "org.gnome.Mutter.RemoteDesktop.Session"
KEYS = {
    "return": 0xFF0D, "enter": 0xFF0D, "tab": 0xFF09, "escape": 0xFF1B, "esc": 0xFF1B,
    "backspace": 0xFF08, "space": 0x0020, "delete": 0xFFFF,
    "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "home": 0xFF50, "end": 0xFF57, "page_up": 0xFF55, "page_down": 0xFF56, "insert": 0xFF63,
    "shift": 0xFFE1, "control": 0xFFE3, "ctrl": 0xFFE3, "alt": 0xFFE9, "super": 0xFFEB,
    "minus": 0x002D, "hyphen": 0x002D, "plus": 0x002B, "equal": 0x003D, "equals": 0x003D,
    "underscore": 0x005F, "comma": 0x002C, "period": 0x002E, "dot": 0x002E,
    "slash": 0x002F, "backslash": 0x005C, "semicolon": 0x003B, "colon": 0x003A,
    "apostrophe": 0x0027, "grave": 0x0060, "bracketleft": 0x005B, "bracketright": 0x005D,
}
KEYS.update({f"f{i}": 0xFFBD + i for i in range(1, 13)})
KEY_ALIASES = {alias.lower():canonical.lower() for canonical, aliases in agnostic.SHARED_KEYS["aliases"].items()
               for alias in aliases}
BUTTONS = {"left": 1, "middle": 2, "right": 3}


def frame_sample(shot, region=None):
    with Image.open(shot["filepath"]) as image:
        if region is not None:
            left, top, right, bottom = region
            if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height):
                raise ValueError("observe_region must be inside the capture")
            image = image.crop(region)
        size = image.size
        image = image.convert("RGB")
        image.thumbnail((512, 512))
        return size, image


def validate_capture_region(region, capture):
    if (not isinstance(region, (list, tuple)) or len(region) != 4 or
            any(type(n) is not int for n in region)):
        raise ValueError("Expected four integer capture-relative coordinates")
    x, y, r, b = capture
    l, t, right, bottom = region
    if not (0 <= l < right <= r-x and 0 <= t < bottom <= b-y):
        raise ValueError("Region must be inside the capture")


def frames_differ(before, after):
    if before[0] != after[0]:
        return True
    # Ignore small changes introduced by lossy screenshot encoding.
    delta = ImageChops.difference(before[1], after[1])
    return any(sum(channel.histogram()[24:]) >= 4 for channel in delta.split())


def deadline_left(deadline_ms):
    return math.inf if deadline_ms is None else (deadline_ms - time.time() * 1000) / 1000


def validate_deadline(deadline_ms):
    # A JSON number can arrive as a float (a JavaScript caller sends 1797668559157 as 1797668559157.0): a whole,
    # finite, non-negative float is the same timestamp. Refused before, so file_chooser and save_image could not be
    # used from such a caller at all (2026-12-19, publishing Eye of Providence 0.1.5).
    ok = (type(deadline_ms) is int or (type(deadline_ms) is float and math.isfinite(deadline_ms)
                                       and deadline_ms.is_integer())) and deadline_ms >= 0
    if deadline_ms is not None and not ok:
        raise ValueError(f"deadline_ms must be a Unix timestamp in milliseconds (got {deadline_ms!r}, "
                         f"{type(deadline_ms).__name__})")


def bounded_int(name, value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")
    return value


def _gset(key, value=None):
    cmd = ["gsettings", "get" if value is None else "set", "org.gnome.desktop.interface", key]
    if value is not None:
        cmd.append(value)
    out = subprocess.run(cmd, check=False, capture_output=True, text=True)
    return out.stdout.strip().strip("'")


class AgentCursor:
    """Purple glow on the pointer and text cursor while this process drives the desktop."""

    theme_name = "AetherionOrb"
    active_size = "48"

    def __init__(self):
        self.theme = None
        self.size = None
        self.lock = None

    def engage(self):
        if self.lock is not None:
            return
        runtime = Path(f"/run/user/{os.getuid()}")
        lock = (runtime / "aetherion-cursor.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.lock = lock
        theme = _gset("cursor-theme") or "Yaru"
        size = _gset("cursor-size") or "24"
        # A previous driver may have died before restoring its temporary theme.
        self.theme, self.size = ("Yaru", "24") if theme in (
            "AetherionAgent", self.theme_name,
        ) else (theme, size)
        _gset("cursor-theme", self.theme_name)
        _gset("cursor-size", self.active_size)

    def restore(self):
        if self.lock is None:
            return
        try:
            if _gset("cursor-theme") == self.theme_name:
                if _gset("cursor-size") == self.active_size:
                    _gset("cursor-size", self.size)
                _gset("cursor-theme", self.theme)
        finally:
            self.lock.close()
            self.lock = None


CURSOR = AgentCursor()


ACTIVITY = agnostic.Activity(pointer_motion.PhysicalMotion())
POINTER_LOCAL = threading.local()


def keyboard_repeat():
    schema = Gio.SettingsSchemaSource.get_default()
    if not schema or not schema.lookup("org.gnome.desktop.peripherals.keyboard", True):
        return None
    s = Gio.Settings.new("org.gnome.desktop.peripherals.keyboard")
    period = s.get_uint("repeat-interval")
    if s.get_boolean("repeat") and period:
        return s.get_uint("delay"), period


class InputSession:
    """Guard Mutter events at the send boundary; key-up must always pass."""
    def __init__(self, desk, raw):
        self.desk, self.raw = desk, raw

    def __getattr__(self, method):
        impl = getattr(self.raw, method)
        if method == "Stop":
            def stop(*args, **kwargs):
                try:
                    return impl(*args, **kwargs)
                finally:
                    ACTIVITY.forget(self, live.now())
            return stop
        if not method.startswith("Notify"):
            return impl
        def send(*args):
            release = method == "NotifyKeyboardKeysym" and not args[-1]
            if not release:
                self.desk.check_input()
                self.desk.check_target(require_focus=True)
            if method == "NotifyKeyboardKeysym":
                sym = int(args[0])
                if release:
                    ACTIVITY.mark(live.now())
                    try:
                        return impl(*args)
                    finally:
                        ACTIVITY.key(self, sym, False, live.now())
                # Modifier/lock keysyms do not generate an autorepeat stream.
                repeat = None if (0xffe1 <= sym <= 0xffee or sym in
                                  (0xff7e, 0xff7f, 0xff14, 0xfe03, 0xfe11)) else keyboard_repeat()
                position = None if ACTIVITY.holding() else self.desk.pointer_position()
                ACTIVITY.key(self, sym, True, live.now, repeat, position)
                try:
                    return impl(*args)
                except Exception:
                    ACTIVITY.key(self, sym, False, live.now())
                    raise
            ACTIVITY.mark(live.now(), pointer=method.startswith("NotifyPointerMotion"))
            return impl(*args)
        return send


# Per-call seat presence check is opt-in via AETHERION_CU_PRESENCE=1;
# guard_status always queries seat idle state on demand.
PRESENCE = os.environ.get("AETHERION_CU_PRESENCE") == "1"


class Desktop:
    def __init__(self):
        self._bus = None
        self.session = None
        self.session_path = None
        self.stream_path = None
        self.window_id = None
        self.input_guard = None
        self.yield_to_user = True

    def pointer_position(self):
        if not getattr(POINTER_LOCAL, "old_bridge", False):
            try:
                return ("shell", *self.window_request("pointer"))
            except (RuntimeError, dbus.DBusException) as exc:
                # Older WindowRequest validates its empty window id before
                # switching on the operation. Don't retry it every 10 ms.
                if "window closed" in str(exc) or "Unknown window operation" in str(exc):
                    POINTER_LOCAL.old_bridge = True
        if not hasattr(POINTER_LOCAL, "xpointer"):
            POINTER_LOCAL.xpointer = pointer_motion.XPointer()
        xy = POINTER_LOCAL.xpointer.read()
        return ("x11", *xy) if xy is not None else None

    def user_state(self, ask=False):
        # ask=True lets guard_status query seat idle state on demand.
        if not PRESENCE and not ask:
            return {"idle_ms": None, "active": False, "last_input_was_ours": False}
        try:
            position = self.pointer_position() if ACTIVITY.holding() else None
            idle = self.bus.call_blocking("org.gnome.Mutter.IdleMonitor",
                "/org/gnome/Mutter/IdleMonitor/Core", "org.gnome.Mutter.IdleMonitor",
                "GetIdletime", "", (), timeout=.25)
            return ACTIVITY.sample(live.now(), int(idle), position)
        except (ValueError, TypeError, dbus.DBusException):
            return {"idle_ms": None, "active": True, "last_input_was_ours": False}

    def check_input(self):
        if self.yield_to_user and self.user_state()["active"]:
            raise agnostic.StopInput("user_active")

    def check_target(self, require_focus=False):
        if not self.window_id:
            return
        try:
            state = self.window_request("inspect", self.window_id)
        except dbus.DBusException as exc:
            if "window closed" in str(exc):
                raise agnostic.StopInput("window_gone") from exc
            raise
        if state.get("minimized", not state["visible"]):
            raise agnostic.StopInput("target_minimized")
        if state["covered"]:
            raise agnostic.StopInput("target_covered")
        if require_focus and not state["focused"]:
            raise agnostic.StopInput("focus_lost")
        return state

    @property
    def bus(self):
        # Let MCP discovery work before graphical login. A disconnected bus
        # invalidates any Mutter session object from the previous login.
        if self._bus is None or not self._bus.get_is_connected():
            if self.session is not None:
                ACTIVITY.forget(self.session, live.now())
            self.session = self.session_path = self.stream_path = None
            self._bus = dbus.SessionBus(private=True)
        return self._bus

    def connector(self):
        config = dbus.Interface(
            self.bus.get_object("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig"),
            "org.gnome.Mutter.DisplayConfig",
        )
        _serial, _monitors, logical, _props = config.GetCurrentState()
        return str(logical[0][5][0][0])

    def ensure(self, pointer=False, *, feedback=True):
        bus = self.bus
        if self.session is not None and (not pointer or self.stream_path):
            return
        self.stop()
        remote = dbus.Interface(
            bus.get_object(BUS_NAME, BUS_PATH),
            BUS_NAME,
        )
        self.session_path = remote.CreateSession()
        session_obj = self.bus.get_object(BUS_NAME, self.session_path)
        self.session = InputSession(self, dbus.Interface(session_obj, SESSION_IFACE))
        if not pointer:
            self.session.Start()
            if feedback:
                CURSOR.engage()
            return
        session_id = str(dbus.Interface(
            session_obj, "org.freedesktop.DBus.Properties",
        ).Get(SESSION_IFACE, "SessionId"))
        screen_cast = dbus.Interface(
            self.bus.get_object("org.gnome.Mutter.ScreenCast", "/org/gnome/Mutter/ScreenCast"),
            "org.gnome.Mutter.ScreenCast",
        )
        cast_path = screen_cast.CreateSession(dbus.Dictionary({
            "remote-desktop-session-id": dbus.String(session_id),
        }, signature="sv"))
        cast = dbus.Interface(
            self.bus.get_object("org.gnome.Mutter.ScreenCast", cast_path),
            "org.gnome.Mutter.ScreenCast.Session",
        )
        # Stream size is the logical desktop. Absolute x,y are in that space.
        self.stream_path = str(cast.RecordMonitor(
            self.connector(),
            dbus.Dictionary({}, signature="sv"),
        ))
        self.session.Start()
        CURSOR.engage()

    def stop(self):
        if self.session is not None:
            try:
                self.session.Stop(timeout=2)
            except dbus.DBusException:
                pass
        self.session = self.session_path = self.stream_path = None

    def scale(self):
        config = dbus.Interface(
            self.bus.get_object("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig"),
            "org.gnome.Mutter.DisplayConfig",
        )
        _serial, _monitors, logical, _props = config.GetCurrentState()
        if not logical:
            return 1.0
        return float(logical[0][2])

    def window_request(self, operation, ident=""):
        key = Path(f"/run/user/{os.getuid()}/aetherion-window-bridge.key")
        # Publish a complete private key atomically, even with multiple clients.
        if not key.exists():
            pending = key.with_name(f"{key.name}.{secrets.token_hex(8)}")
            fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "w") as stream:
                    stream.write(secrets.token_hex(32))
                try:
                    os.link(pending, key)
                except FileExistsError:
                    pass
            finally:
                pending.unlink()
        try:
            result = self.bus.call_blocking(
                "org.gnome.Shell", "/org/aetherion/ComputerUse",
                "org.aetherion.ComputerUse", "WindowRequest", "sss",
                (key.read_text(), operation, ident), timeout=3,
            )
        except dbus.DBusException as exc:
            if exc.get_dbus_name() in ("org.freedesktop.DBus.Error.UnknownMethod",
                                       "org.freedesktop.DBus.Error.UnknownObject"):
                raise RuntimeError("Aetherion window bridge is not loaded. Log out and back in to load the extension update.") from exc
            raise
        return json.loads(result)

    def target(self, activate=False):
        if not self.window_id:
            raise RuntimeError("Attach to a window first with list_windows and attach_window")
        if self.input_guard:
            activate = False
        if activate:
            self.check_input()
            self.check_target()
            if self.user_state()["active"]:
                activate = False
        state = self.window_request("focus" if activate else "inspect", self.window_id)
        if activate:
            for _ in range(8):
                if state["focused"] and state["visible"]:
                    break
                time.sleep(0.035)
                state = self.window_request("inspect", self.window_id)
        if not state["focused"] or not state["visible"]:
            if self.input_guard:
                raise StaleLiveFrame("Attached window lost focus or visibility")
            raise RuntimeError("Attached window is not focused and visible; no input sent")
        return state

    def app_region(self, state):
        return self.surface_geometry(state)[0]

    def broadcast_focus(self):
        """Only the explicitly listed broadcast destination may be raised."""
        def eligible(w):
            if w.get("minimized", not w["visible"]):
                raise agnostic.StopInput("target_minimized")
            sw, sh = w["screen"]
            for item in (w,*w.get("popups",[])):
                x,y,width,height = item["rect"]
                if not (0<=x<x+width<=sw and 0<=y<y+height<=sh):
                    raise agnostic.StopInput("target_offscreen")
            if not w["visible"]:
                raise agnostic.StopInput("target_hidden")

        self.check_input()
        w = self.inspect()
        eligible(w)
        if not w["focused"] or w["covered"]:
            self.check_input()
            # The original bridge can activate covered windows with "focus".
            # The intermediate bridge may decline; check the resulting stack.
            w = self.window_request("broadcast_focus" if w.get("broadcast_focus") else "focus",self.window_id)
            for _ in range(8):
                eligible(w)
                if w["focused"] and not w["covered"]:
                    break
                time.sleep(.035)
                self.check_input()
                w = self.inspect()
        eligible(w)
        self.check_target(require_focus=True)

    def surface_geometry(self, state):
        rects = [state["rect"], *(p["rect"] for p in state.get("popups", []))]
        sw, sh = state["screen"]
        if state["monitors"] != 1 or state["covered"] or not all(
            0 <= x < x + width <= sw and 0 <= y < y + height <= sh
            for x, y, width, height in rects
        ):
            reasons = []
            if state["monitors"] != 1:
                reasons.append(f"window spans {state['monitors']} monitors; move it onto one")
            if state["covered"]:
                reasons.append("another window covers it; raise or move that window, then retry")
            offscreen = [r for r in rects if not (0 <= r[0] and 0 <= r[1]
                                                 and r[0] + r[2] <= sw and r[1] + r[3] <= sh)]
            if offscreen:
                x, y, width, height = offscreen[0]
                reasons.append(f"rect {[x, y, width, height]} exceeds screen {[sw, sh]}; "
                               "restore or move the window fully on screen")
            reasons = reasons or ["window geometry is empty"]
            raise RuntimeError("App coordinates require one monitor and an unobstructed, fully onscreen window: "
                               + "; ".join(reasons))
        scale = self.scale()
        if not math.isfinite(scale) or scale <= 0:
            raise RuntimeError("Invalid monitor scale")
        boxes = tuple(tuple(round(v * scale) for v in (x, y, x+w, y+h))
                      for x, y, w, h in rects)
        return ((min(r[0] for r in boxes), min(r[1] for r in boxes),
                 max(r[2] for r in boxes), max(r[3] for r in boxes)), boxes)

    def capture_geometry(self, state):
        region, boxes = self.surface_geometry(state)
        capture = {"window_id": self.window_id, "region": list(region)}
        if state.get("popups"):
            capture["surfaces"] = [{"id": p["id"], "region": list(box)} for p, box in
                                   zip([{"id": self.window_id}, *state["popups"]], boxes)]
        return capture

    def inspect(self):
        if not self.window_id:
            raise ValueError("Attach a window first")
        return self.window_request("inspect", self.window_id)

    def actor_screenshot(self):
        with tempfile.TemporaryDirectory(prefix="aetherioncu-", dir=f"/run/user/{os.getuid()}") as directory:
            state = self.window_request("actor:" + Path(directory).name, self.window_id)
            geometry = {**state, "covered": False}
            capture = self.capture_geometry(geometry)
            region, boxes = self.surface_geometry(geometry)
            image = Image.new("RGB", (region[2]-region[0], region[3]-region[1]))
            rects = [state["rect"], *(p["rect"] for p in state.get("popups", []))]
            for i, ((bx, by, bw, bh), (x, y, w, h), (l,t,r,b)) in enumerate(
                    zip(state["buffers"], rects, boxes, strict=True)):
                with Image.open(Path(directory)/f"{i}.png") as raw:
                    sx, sy = raw.width/bw, raw.height/bh
                    tile = raw.crop((round((x-bx)*sx), round((y-by)*sy),
                                     round((x+w-bx)*sx), round((y+h-by)*sy))).convert("RGBA")
                    tile = tile.resize((r-l, b-t), Image.Resampling.LANCZOS)
                    image.paste(tile, (l-region[0], t-region[1]), tile)
            scale = self.scale()
            sw, sh = state["screen"]
            return {"capture": capture, "source": "window_actor", "format": "webp",
                    "capture_feedback": "none", "captured_ms": state["captured_ms"],
                    "width": image.width, "height": image.height, "scale": scale,
                    "origin_x": region[0], "origin_y": region[1],
                    "desktop_width": round(sw*scale), "desktop_height": round(sh*scale),
                    "filepath": save_ui_image(image)}

    def app_screenshot(self, *, activate=False, timeout_ms=8000, lossless=False):
        state = self.inspect()
        if not state["visible"]:
            raise RuntimeError("Attached window is hidden or minimized")
        if state.get("actor_capture"):
            return self.actor_screenshot()
        if state["covered"]:
            raise ExtensionNeeded("Covered-window capture requires the updated GNOME extension")
        capture = self.capture_geometry(state)
        region, boxes = self.surface_geometry(state)

        def validate(width, height):
            if (width, height) != tuple(round(v * self.scale()) for v in state["screen"]):
                raise RuntimeError("Screenshot dimensions do not match the monitor geometry")
            current = self.inspect()
            if not current["visible"] or capture != self.capture_geometry(current):
                raise RuntimeError("Attached window or popups changed during capture")

        result = self.screenshot(region, validate=validate, timeout_ms=timeout_ms, lossless=lossless)
        if len(boxes) > 1:
            # The bounding rectangle can include unrelated desktop pixels
            # between surfaces. Never expose those pixels.
            with Image.open(result["filepath"]) as raw:
                masked = Image.new("RGB", raw.size)
                offsets = [[a-region[0], b-region[1], c-region[0], d-region[1]] for a,b,c,d in boxes]
                for box in offsets:
                    masked.paste(raw.crop(box), box[:2])
                data = io.BytesIO()
                masked.save(data, format="WEBP", lossless=True, method=2)
            p = Path(result["filepath"])
            safe = store_screenshot(SHOT_DIR, f"desktop-aetherioncu{time.time_ns()}.webp", data.getbuffer())
            p.unlink(missing_ok=True)
            result["filepath"] = str(safe)
        return {**result, "capture": capture, "source": "visible_crop"}

    def app_click(self, x, y, capture, button="left", count=1, *, deadline_ms=None):
        validate_deadline(deadline_ms)
        if deadline_left(deadline_ms) <= 0:
            return {"clicks_sent": 0, "stop_reason": "deadline", "delivery": "not_dispatched"}
        state = self.target(activate=True)
        current = self.capture_geometry(state)
        region, boxes = self.surface_geometry(state)
        left, top, right, bottom = region
        supplied = {**capture, "region": list(capture.get("region", ()))}
        if supplied != current:
            raise RuntimeError("Window or bounds changed since capture; take another app screenshot")
        if not any(a <= left+x < c and b <= top+y < d for a,b,c,d in boxes):
            raise ValueError("Click is outside the app screenshot")
        return {**self.click(left+x, top+y, button, count, app_capture=current,
                             deadline_ms=deadline_ms),
                "window_id": self.window_id, "image_x": x, "image_y": y, "frame_box": list(current["region"])}

    def app_drag(self, x0, y0, x1, y1, capture, button="left", steps=12, hold_ms=120, *, deadline_ms=None):
        """Press at (x0, y0) of an app screenshot, move to (x1, y1), release: dragging a label, a slider, a
        splitter or a canvas object. Both ends must lie in the screenshot the capture came from."""
        validate_deadline(deadline_ms)
        if deadline_left(deadline_ms) <= 0:
            return {"drags_sent": 0, "stop_reason": "deadline", "delivery": "not_dispatched"}
        state = self.target(activate=True)
        current = self.capture_geometry(state)
        region, boxes = self.surface_geometry(state)
        left, top, _right, _bottom = region
        supplied = {**capture, "region": list(capture.get("region", ()))}
        if supplied != current:
            raise RuntimeError("Window or bounds changed since capture; take another app screenshot")
        for x, y in ((x0, y0), (x1, y1)):
            if not any(a <= left+x < c and b <= top+y < d for a,b,c,d in boxes):
                raise ValueError("Drag start or end is outside the app screenshot")
        return {**self.drag(left+x0, top+y0, left+x1, top+y1, button, steps, hold_ms, app_capture=current,
                            deadline_ms=deadline_ms),
                "window_id": self.window_id, "image_from": [x0, y0], "image_to": [x1, y1],
                "frame_box": list(current["region"])}

    def observe(self, timeout_ms=8000, *, activate=False, lossless=False):
        if self.window_id:
            return self.app_screenshot(activate=activate, timeout_ms=timeout_ms, lossless=lossless)
        return self.screenshot(timeout_ms=timeout_ms, lossless=lossless)

    def act_and_observe(self, action, *, settle_ms=0, wait_for_change_ms=0,
                        observe_region=None, deadline_ms=None, expected_size=None, ignore_regions=()):
        bounded_int("settle_ms", settle_ms, 0, 2000)
        bounded_int("wait_for_change_ms", wait_for_change_ms, 0, 5000)
        validate_deadline(deadline_ms)
        left = deadline_left(deadline_ms)
        if left <= 0:
            return {"input": None, "stop_reason": "deadline", "frame_changed": None}
        lossless = True
        before = self.observe(max(1, int(min(8, left) * 1000)), lossless=lossless)
        t_before = before.get("captured_ms", time.time_ns() // 1000000)
        mask = agnostic.ignore_mask((before["width"], before["height"]), ignore_regions)
        if expected_size is not None and expected_size != (before["width"], before["height"]):
            raise ValueError("Window resized; reattach with an updated observation region")
        baseline = frame_sample(before, observe_region)
        if deadline_left(deadline_ms) <= 0:
            return {"input": None, "stop_reason": "deadline", "frame_changed": None}
        start = time.monotonic()
        dispatched = action()
        result = {"input": dispatched, "frame_changed": None, "before": before,
                  "observe_region": observe_region,
                  "input_elapsed_ms": round((time.monotonic() - start) * 1000)}
        if dispatched.get("stop_reason") == "deadline":
            result["stop_reason"] = "deadline"
            return result
        if dispatched.get("stop_reason") == "stale":
            result["stop_reason"] = "stale"
            return result
        end = time.monotonic() + (settle_ms + wait_for_change_ms) / 1000
        time.sleep(max(0, min(settle_ms / 1000, deadline_left(deadline_ms))))
        while deadline_left(deadline_ms) > 0:
            # With no wait requested, capture once. Otherwise cap each attempt
            # by the wait budget, including the first capture.
            remaining = min(deadline_left(deadline_ms),
                            end - time.monotonic() if wait_for_change_ms else 8)
            if remaining <= 0:
                break
            try:
                shot = self.observe(max(1, int(min(remaining, 8) * 1000)), lossless=lossless)
                t_after = shot.get("captured_ms", time.time_ns() // 1000000)
                with Image.open(before["filepath"]) as a, Image.open(shot["filepath"]) as b:
                    strip, metrics = agnostic.proof_images(a, b, mask)
                result["proof"] = {**metrics, "before": before["filepath"], "after": shot["filepath"],
                                   "strip": save_ui_image(strip), "t_before_ms": t_before,
                                   "t_after_ms": t_after, "ignored": list(ignore_regions)}
                if observe_region is not None and (
                    (before["width"], before["height"]) != (shot["width"], shot["height"])
                ):
                    raise ValueError("Capture size changed during scoped observation")
                result.update(screenshot=shot,
                              frame_changed=frames_differ(baseline, frame_sample(shot, observe_region)))
            except TimeoutError as exc:
                if wait_for_change_ms:
                    break
                result.update(observation_error=str(exc), stop_reason="observation_error")
                return result
            except (OSError, RuntimeError, ValueError, dbus.DBusException) as exc:
                result.update(observation_error=str(exc), stop_reason="observation_error")
                return result
            if result["frame_changed"]:
                result["stop_reason"] = "frame_changed"
                return result
            if not wait_for_change_ms:
                result["stop_reason"] = "observed"
                return result
            time.sleep(max(0, min(.08, end - time.monotonic(), deadline_left(deadline_ms))))
        result["stop_reason"] = "deadline" if deadline_left(deadline_ms) <= 0 else "wait_timeout"
        return result

    def turn_state(self, deadline_ms=None, ready_text=None, region=None):
        validate_deadline(deadline_ms)
        if ready_text is not None and not ready_text.strip():
            raise ValueError("ready_text must not be empty")
        state = self.window_request("inspect", self.window_id) if self.window_id else None
        remaining = deadline_left(deadline_ms)
        result = {
            "window": state, "mode": "attached" if state else "desktop",
            "input_state": ("deadline" if remaining <= 0 else "desktop" if state is None
                            else "focused" if state["focused"] and state["visible"]
                            else "focus_required"),
            "observation_state": ("desktop" if state is None else
                                  "obstructed" if state["covered"] or not state["visible"] else
                                  "visible"),
            "remaining_ms": None if deadline_ms is None else max(0, int(remaining * 1000)),
            "application_ready": None, "pointer_lock": None,
        }
        if ready_text and remaining > 0:
            if not state and region is None:
                raise ValueError("Attach a window or specify a region for readiness OCR")
            try:
                timeout = max(1, int(min(8, remaining) * 1000))
                shot = (self.app_screenshot(activate=False, timeout_ms=timeout) if state
                        else self.screenshot(region, timeout_ms=timeout))
                text_observed = bool(find_ocr(" ".join(ready_text.split()), shot["filepath"],
                                              limit=1, region=region if state else None))
                result.update(screenshot=shot, ready_text_observed=text_observed,
                              application_ready=True if text_observed else None)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, dbus.DBusException) as exc:
                result["observation_error"] = str(exc)
            if deadline_ms is not None:
                result["remaining_ms"] = max(0, int(deadline_left(deadline_ms) * 1000))
                if not result["remaining_ms"]:
                    result["input_state"] = "deadline"
        return result

    def release_pointer_capture(self, focus_window_id):
        # A compositor focus handoff lets a browser release its own capture
        # without sending Escape (or any other input) to the document.
        self.target()
        source = self.window_id
        if focus_window_id == source:
            raise ValueError("Choose a different window for the focus handoff")
        self.window_id = focus_window_id
        try:
            destination = self.target(activate=True)
            if self.window_request("inspect", source)["focused"]:
                raise RuntimeError("Source window still has focus")
        except Exception:
            self.window_id = source
            raise
        # Do not refocus automatically: that would undo the handoff.
        self.window_id = None
        return {"source_window_id": source, "focused_window_id": destination["id"],
                "focus_handoff_verified": True, "escape_sent": False,
                "pointer_lock": None, "mode": "desktop"}

    def input_sequence(self, steps, deadline_ms=None):
        plan = agnostic.sequence_plan(steps, self.keysym)
        validate_deadline(deadline_ms)

        def check():
            if deadline_left(deadline_ms) <= 0:
                raise agnostic.StopInput("deadline")
            if self.window_id:
                try:
                    self.check_target(require_focus=True)
                except agnostic.StopInput as exc:
                    if str(exc) in ("target_covered", "target_minimized"):
                        raise agnostic.StopInput("focus_lost") from exc
                    raise
            self.check_input()

        def send(sym, pressed):
            self.ensure()
            try:
                if pressed:
                    check()
                self.session.NotifyKeyboardKeysym(dbus.UInt32(sym), pressed)
            except agnostic.StopInput as exc:
                if str(exc) in ("target_minimized", "target_covered"):
                    raise agnostic.StopInput("focus_lost") from exc
                raise

        try:
            if self.window_id and deadline_left(deadline_ms) > 0:
                self.target(activate=True)
            return agnostic.run_sequence(plan, send, check)
        except dbus.DBusException as exc:
            if "window closed" in str(exc):
                return {"steps_done": 0, "stop_reason": "window_gone", "timeline": []}
            raise

    def hold_key(self, key, duration_ms, deadline_ms=None):
        bounded_int("duration_ms", duration_ms, 1, 5000)
        validate_deadline(deadline_ms)
        if deadline_left(deadline_ms) * 1000 <= duration_ms:
            return {"key": key, "sent": False, "stop_reason": "deadline"}
        if self.window_id:
            self.target(activate=True)
        return self.press_key(key, hold_ms=duration_ms, deadline_ms=deadline_ms)

    def repeat_key(self, key, count, hold_ms=45, gap_ms=90, deadline_ms=None,
                   region=None, stop_on_text=None, ocr_scale=1):
        bounded_int("count", count, 1, 32)
        return self.press_keys([key] * count, hold_ms, gap_ms, deadline_ms,
                               region=region, stop_on_text=stop_on_text, ocr_scale=ocr_scale)

    def screenshot(self, region=None, *, validate=None, timeout_ms=8000, lossless=False):
        if os.environ.get("AETHERION_CU_CAPTURE_ORB", "1") == "0":
            return self._portal_screenshot(region, validate, timeout_ms, lossless)
        # The optional GNOME extension consumes this one-shot marker when
        # the portal asks Shell to flash. Capture still goes through the portal.
        runtime = Path(f"/run/user/{os.getuid()}")
        marker = runtime / "aetherion-capture-orb.request"
        with (runtime / "aetherion-capture-orb.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending = marker.with_suffix(".pending")
            pending.write_text(str(GLib.get_monotonic_time()))
            pending.replace(marker)
            try:
                result = self._portal_screenshot(region, validate, timeout_ms, lossless)
                result["capture_feedback"] = "orb" if not marker.exists() else "portal"
                return result
            finally:
                marker.unlink(missing_ok=True)

    def _portal_screenshot(self, region=None, validate=None, timeout_ms=8000, lossless=False):
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        portal = dbus.Interface(
            self.bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop"),
            "org.freedesktop.portal.Screenshot",
        )
        token = f"aetherioncu{time.time_ns()}"
        options = dbus.Dictionary({
            "interactive": dbus.Boolean(False),
            "handle_token": dbus.String(token),
        }, signature="sv")
        end = time.monotonic() + timeout_ms / 1000
        try:
            request = str(portal.Screenshot("", options, timeout=timeout_ms / 1000))
        except dbus.DBusException as exc:
            if exc.get_dbus_name() in ("org.freedesktop.DBus.Error.NoReply",
                                       "org.freedesktop.DBus.Error.Timeout"):
                raise TimeoutError("Screenshot request timed out") from exc
            raise
        loop_result = {}
        loop = GLib.MainLoop()

        def on_response(response, results):
            loop_result["response"] = int(response)
            loop_result["results"] = dict(results)
            loop.quit()

        receiver = self.bus.add_signal_receiver(
            on_response,
            signal_name="Response",
            dbus_interface="org.freedesktop.portal.Request",
            path=request,
        )
        timer = GLib.timeout_add(max(1, int((end - time.monotonic()) * 1000)), loop.quit)
        try:
            loop.run()
        finally:
            receiver.remove()
            if loop_result:
                GLib.source_remove(timer)
        if not loop_result:
            raise TimeoutError("Screenshot portal response timed out")
        if loop_result.get("response") != 0:
            raise RuntimeError(f"screenshot denied: {loop_result}")
        uri = str(loop_result["results"]["uri"])
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
            raise RuntimeError("screenshot portal did not return a local file")
        src = Path(unquote(parsed.path))
        try:
            with Image.open(src) as image:
                width, height = image.size
                if validate:
                    validate(width, height)
                if region is not None:
                    left, top, right, bottom = region
                    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
                        raise ValueError("region must be inside the screenshot: left top right bottom")
                data = io.BytesIO()
                (image if region is None else image.crop(region)).convert("RGB").save(
                    data, format="WEBP", quality=82, lossless=lossless, method=3,
                )
        finally:
            try:
                if src.parent == Path.home() / "Pictures" and src.name.startswith("Screenshot"):
                    src.unlink(missing_ok=True)
            except OSError:
                pass
        scale = self.scale()
        out = store_screenshot(SHOT_DIR, f"desktop-{token}.webp", data.getbuffer())
        result = {
            "filepath": str(out),
            "format": "webp",
            "width": width,
            "height": height,
            "scale": scale,
            "logical_width": round(width / scale),
            "logical_height": round(height / scale),
        }
        if region is not None:
            result.update(width=right-left, height=bottom-top, origin_x=left, origin_y=top,
                          desktop_width=width, desktop_height=height)
            result.pop("logical_width")
            result.pop("logical_height")
        return result

    def _logical(self, x, y):
        scale = self.scale()
        return float(x) / scale, float(y) / scale

    def ydo(self, *args):
        self.check_input()
        self.check_target(require_focus=True)
        socket = os.environ.get("AETHERION_CU_YDOTOOL_SOCKET", "/run/aetherion-computer-use/ydotool.sock")
        env = {**os.environ, "YDOTOOL_SOCKET": socket}
        ACTIVITY.mark(live.now())
        subprocess.run(["ydotool", *args], check=True, env=env, capture_output=True)

    def move(self, x, y):
        # The screen-cast stream reports a logical size, but absolute
        # positions land in screenshot pixels. Pass the screenshot pixel
        # through directly; scale is still read so HiDPI changes are visible.
        self.ensure(pointer=True)
        scale = self.scale()
        sx, sy = float(x), float(y)
        try:
            self.session.NotifyPointerMotionAbsolute(
                self.stream_path, dbus.Double(sx), dbus.Double(sy),
            )
        except dbus.DBusException:
            self.session = None
            self.stream_path = None
            self.ensure(pointer=True)
            self.session.NotifyPointerMotionAbsolute(
                self.stream_path, dbus.Double(sx), dbus.Double(sy),
            )
        return {
            "x": x, "y": y, "logical_x": sx / scale, "logical_y": sy / scale,
            "scale": scale, "input": "mutter",
        }

    def nudge(self, dx, dy, button=None, count=1, steps=1, deadline_ms=None):
        """Relative pointer motion, optionally followed by a click where the pointer now is.
        An application that captured the pointer (a game canvas under pointer lock) ignores
        absolute positions and reads only this kind of motion."""
        validate_deadline(deadline_ms)
        for name, value in (("dx", dx), ("dy", dy)):
            if not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 4000:
                raise ValueError(f"{name} must be a number between -4000 and 4000")
        bounded_int("steps", steps, 1, 60)
        bounded_int("count", count, 1, 3)
        if button not in (None, "left", "right", "middle"):
            raise ValueError("button must be left, right or middle")
        if deadline_left(deadline_ms) <= 0:
            return {"moved": False, "clicks_sent": 0, "stop_reason": "deadline", "delivery": "not_dispatched"}
        self.ensure(pointer=True)
        if self.input_guard:
            self.input_guard(self.target())
        elif self.window_id:
            self.target()
        for _ in range(steps):
            self.session.NotifyPointerMotionRelative(dbus.Double(dx / steps), dbus.Double(dy / steps))
            if steps > 1:
                time.sleep(0.012)
        sent = 0
        if button:
            time.sleep(0.08)
            code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[button]
            for _ in range(count):
                self.ydo("click", code)
                sent += 1
                if count > 1:
                    time.sleep(0.05)
        return {"dx": dx, "dy": dy, "steps": steps, "moved": True, "input": "mutter-relative",
                "clicks_sent": sent, "stop_reason": "completed", "delivery": "dispatched",
                "application_received": None,
                "note": "Relative units are device motion, not screenshot pixels; an application may scale them. Look at where its own cursor went before clicking."}

    def click(self, x, y, button="left", count=1, *, app_capture=None, deadline_ms=None):
        validate_deadline(deadline_ms)
        if deadline_left(deadline_ms) <= 0:
            return {"clicks_sent": 0, "stop_reason": "deadline", "delivery": "not_dispatched"}
        # Absolute motion takes screenshot pixels on this setup.
        # Mutter's button event does not land; the real pointer does, once
        # it has been placed. ydotool clicks that pointer without moving it.
        if self.input_guard:
            self.input_guard(self.target())
        moved = self.move(x, y)
        time.sleep(0.08)
        code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[button]
        count = max(1, int(count))
        sent = 0
        reason = "completed"
        input_error = None
        for _ in range(count):
            if app_capture is not None and self.capture_geometry(self.target()) != app_capture:
                raise RuntimeError("Attached window moved before click")
            if self.input_guard:
                try:
                    self.input_guard(self.target())
                except StaleLiveFrame as exc:
                    reason, input_error = "stale", str(exc)
                    break
            if deadline_left(deadline_ms) <= 0:
                reason = "deadline"
                break
            try:
                self.ydo("click", code)
            except (OSError, subprocess.SubprocessError) as exc:
                reason, input_error = "input_error", str(exc)
                break
            sent += 1
            if count > 1:
                time.sleep(0.05)
        return {
            "x": x, "y": y, "button": button, "count": count,
            "scale": moved["scale"], "logical_x": moved["logical_x"],
            "logical_y": moved["logical_y"], "input": "mutter+ydotool",
            "clicks_sent": sent, "stop_reason": reason,
            "delivery": "dispatched" if sent else ("unknown" if reason == "input_error" else "not_dispatched"),
            "application_received": None,
            **({"input_error": input_error} if input_error else {}),
        }

    def drag(self, x0, y0, x1, y1, button="left", steps=12, hold_ms=120, *, app_capture=None, deadline_ms=None):
        # The same real pointer as click: placed by absolute motion, the button held with ydotool's down code (0x4N)
        # and let go with its up code (0x8N). The button is always released, whatever happens between.
        for v in (x0, y0, x1, y1):
            if type(v) not in (int, float) or not math.isfinite(v):
                raise ValueError("Drag points must be finite numbers")
        steps = bounded_int("steps", steps, 1, 60)
        hold_ms = bounded_int("hold_ms", hold_ms, 0, 2000)
        validate_deadline(deadline_ms)
        if deadline_left(deadline_ms) <= 0:
            return {"drags_sent": 0, "stop_reason": "deadline", "delivery": "not_dispatched"}
        if self.input_guard:
            self.input_guard(self.target())
        moved = self.move(x0, y0)
        time.sleep(0.08)
        n = {"left": 0, "right": 1, "middle": 2}[button]
        down, up = f"0x{0x40 + n:X}", f"0x{0x80 + n:X}"
        reason, input_error, pressed = "completed", None, False
        try:
            if app_capture is not None and self.capture_geometry(self.target()) != app_capture:
                raise RuntimeError("Attached window moved before drag")
            self.ydo("click", down)
            pressed = True
            time.sleep(hold_ms / 1000)
            for i in range(1, steps + 1):  # small moves: an application can miss one large jump
                if deadline_left(deadline_ms) <= 0:
                    reason = "deadline"
                    break
                t = i / steps
                self.move(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
                time.sleep(0.016)
            time.sleep(0.05)
        except (OSError, subprocess.SubprocessError) as exc:
            reason, input_error = "input_error", str(exc)
        finally:
            if pressed:
                try:
                    self.ydo("click", up)
                except (OSError, subprocess.SubprocessError) as exc:
                    reason, input_error = "release_error", str(exc)
        return {"from": [x0, y0], "to": [x1, y1], "button": button, "steps": steps, "hold_ms": hold_ms,
                "scale": moved["scale"], "input": "mutter+ydotool", "drags_sent": 1 if pressed else 0,
                "stop_reason": reason, "delivery": "dispatched" if pressed else "not_dispatched",
                "application_received": None, **({"input_error": input_error} if input_error else {})}

    def scroll(self, dx, dy):
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (dx,dy)):
            raise ValueError("Wheel deltas must be finite numbers")
        if self.window_id:
            state = self.target(activate=True)
            _, boxes = self.surface_geometry(state)
            l,t,r,b = boxes[-1]
            self.move((l+r)//2,(t+b)//2)
            if self.surface_geometry(self.target())[1] != boxes:
                raise ValueError("Window moved before scroll")
        # Use the virtual mouse used by click for wheel detents: XWayland
        # clients receive Button-4/5 from REL_WHEEL, not a smooth-axis hint.
        # Positive evdev wheel Y means up; the tool's positive Y means down.
        socket = Path(os.environ.get("AETHERION_CU_YDOTOOL_SOCKET","/run/aetherion-computer-use/ydotool.sock"))
        xsteps,ysteps = (int(v) if abs(v)<=120 else 0 for v in (dx,dy))
        discrete = (xsteps or ysteps) and socket.is_socket()
        if discrete:
            self.ydo("mousemove","--wheel","--",str(xsteps),str(-ysteps))
        xrem,yrem = (dx-xsteps,dy-ysteps) if discrete else (dx,dy)
        smooth = xrem or yrem
        if smooth:
            # Exactly the live driver's path, for continuous remainders or
            # machines without the pointer service. Never retry a sent notch.
            self.ensure()
            self.session.NotifyPointerAxis(dbus.Double(float(xrem)),dbus.Double(float(yrem)),dbus.UInt32(0))
        return {"dx":dx,"dy":dy,"wheel_dispatch":"ydotool+mutter" if discrete and smooth else
                "ydotool" if discrete else "mutter" if smooth else "none"}

    def keysym(self, name):
        key = name.lower()
        key = KEY_ALIASES.get(key, key)
        if key in KEYS:
            return KEYS[key]
        if len(name) == 1:
            return ord(name)
        raise ValueError(f"unknown key: {name}")

    def press_key(self, key, hold_ms=0, deadline_ms=None):
        self.ensure()
        parts = agnostic.chord_parts(key)
        syms = [self.keysym(part) for part in parts]
        pressed = []
        try:
            if self.window_id:
                state = self.target()
                if self.input_guard:
                    self.input_guard(state)
            if deadline_left(deadline_ms) * 1000 <= hold_ms:
                return {"key": key, "sent": False, "stop_reason": "deadline"}
            for sym in syms:
                self.session.NotifyKeyboardKeysym(dbus.UInt32(sym), True)
                pressed.append(sym)
            if hold_ms:
                end = time.monotonic() + hold_ms / 1000
                while (remaining := min(end - time.monotonic(), deadline_left(deadline_ms))) > 0:
                    time.sleep(min(remaining, agnostic.HOLD_POLL_S))
                    self.check_input()
                    if self.window_id:
                        self.target()
        finally:
            release_error = None
            for sym in reversed(pressed):
                try:
                    self.session.NotifyKeyboardKeysym(dbus.UInt32(sym), False)
                except dbus.DBusException as exc:
                    release_error = exc
            if release_error is not None:
                raise agnostic.StopInput("key_release_failed") from release_error
        return {"key": key, "sent": True, "stop_reason": "completed"}

    def press_keys(self, keys, hold_ms=45, gap_ms=90, deadline_ms=None,
                   region=None, expect_text=None, stop_on_text=None, ocr_scale=1):
        if not isinstance(keys, list) or not 1 <= len(keys) <= 32:
            raise ValueError("provide 1 to 32 key chords")
        for value in (hold_ms, gap_ms):
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError("hold_ms and gap_ms must be non-negative numbers")
        if hold_ms > 500:
            raise ValueError("hold_ms is at most 500 in a batch; use hold_key for a longer hold (up to 5000 ms)")
        if gap_ms > 2000:
            raise ValueError("gap_ms is at most 2000; for a longer pause between keys send two batches")
        for key in keys:
            if not isinstance(key, str):
                raise ValueError("key chords must be strings")
            parts = agnostic.chord_parts(key)
            if not parts:
                raise ValueError("empty key chord")
            for part in parts:
                self.keysym(part)
        validate_deadline(deadline_ms)
        for text in (expect_text, stop_on_text):
            if text is not None and (not isinstance(text, str) or not text.strip()):
                raise ValueError("text checks require nonempty text")
        bounded_int("ocr_scale", ocr_scale, 1, 3)
        if expect_text is not None or stop_on_text is not None:
            if not self.window_id and (not isinstance(region, (list, tuple)) or len(region) != 4
                    or any(type(n) is not int or n < 0 for n in region)
                    or region[0] >= region[2] or region[1] >= region[3]):
                raise ValueError("text checks require a valid screenshot region")
            if stop_on_text is not None and len(keys) > 8:
                raise ValueError("stop-on-text batches are limited to 8 chords")

        result = {"keys_sent": 0, "stop_reason": "completed"}
        if expect_text is not None:
            result["expected_text_observed"] = None

        def expired(reserve_ms=0):
            return deadline_ms is not None and time.time() * 1000 + reserve_ms >= deadline_ms

        def check_text(text):
            budget = max(1, int(min(8, deadline_left(deadline_ms))*1000))
            shot = (self.app_screenshot(activate=False, timeout_ms=budget, lossless=ocr_scale > 1)
                    if self.window_id else self.screenshot(region, timeout_ms=budget, lossless=ocr_scale > 1))
            result["screenshot"] = shot
            return bool(find_ocr(" ".join(text.split()), shot["filepath"], limit=1,
                                 region=region if self.window_id else None, scale=ocr_scale,
                                 timeout=min(15, max(.001, deadline_left(deadline_ms)))))

        if expired():
            result["stop_reason"] = "deadline"
            return result
        if self.window_id:
            state = self.target(activate=True)
            if region is not None and (expect_text is not None or stop_on_text is not None):
                validate_capture_region(region, self.app_region(state))
        try:
            # Fail closed if the initial stop check cannot see the target region.
            if stop_on_text is not None and check_text(stop_on_text):
                result["stop_reason"] = "stop_text"
                return result
        except Exception as exc:
            result.update(stop_reason="observation_error", error=str(exc))
            return result

        for index, key in enumerate(keys):
            if expired(hold_ms + (gap_ms if index else 0)):
                result["stop_reason"] = "deadline"
                break
            if index:
                time.sleep(gap_ms / 1000)
            if expired(hold_ms):
                result["stop_reason"] = "deadline"
                break
            try:
                key_result = self.press_key(key, hold_ms=hold_ms, deadline_ms=deadline_ms)
                if not key_result["sent"]:
                    result["stop_reason"] = "deadline"
                    break
            except RuntimeError as exc:
                if not self.window_id:
                    raise
                result.update(stop_reason="stale" if isinstance(exc, StaleLiveFrame)
                              else "input_error", error=str(exc))
                break
            result["keys_sent"] += 1
            if stop_on_text is not None and not expired():
                try:
                    if check_text(stop_on_text):
                        result["stop_reason"] = "stop_text"
                        break
                except Exception as exc:
                    result.update(stop_reason="observation_error", error=str(exc))
                    break
        if expect_text is not None and not expired() and result["stop_reason"] in ("completed", "stop_text"):
            try:
                result["expected_text_observed"] = check_text(expect_text)
            except Exception as exc:
                result["observation_error"] = str(exc)
        return result

    def type_text(self, text, gap_ms=15, hold_ms=12, deadline_ms=None, verify=False):
        bounded_int("gap_ms", gap_ms, 0, 250)
        bounded_int("hold_ms", hold_ms, 0, 250)
        validate_deadline(deadline_ms)
        if any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 or 0xd800 <= ord(c) <= 0xdfff for c in text):
            raise ValueError("Unsupported control character or invalid Unicode")
        result = {"typed": 0, "dispatched_text": "", "field_value": None, "verified": None,
                  "stop_reason": "completed"}
        if deadline_left(deadline_ms) <= 0:
            return {**result, "stop_reason": "deadline"}
        if self.window_id:
            self.target(activate=True)
        if verify and not self.window_id:
            raise ValueError("Attach a window to verify a field value")
        self.ensure()
        for char in text:
            sym = ord(char)
            if char == "\n":
                sym = KEYS["return"]
            elif char == "\t":
                sym = KEYS["tab"]
            elif sym > 0xFF:
                sym |= 0x01000000
            try:
                if self.window_id:
                    self.target()
                if deadline_left(deadline_ms) <= hold_ms / 1000:
                    result["stop_reason"] = "deadline"
                    break
                self.session.NotifyKeyboardKeysym(dbus.UInt32(sym), True)
                try:
                    time.sleep(hold_ms / 1000)
                finally:
                    self.session.NotifyKeyboardKeysym(dbus.UInt32(sym), False)
            except (RuntimeError, dbus.DBusException) as exc:
                result.update(stop_reason="input_error", input_error=str(exc))
                break
            result["typed"] += 1
            time.sleep(max(0, min(gap_ms / 1000, deadline_left(deadline_ms))))
        result["dispatched_text"] = text[:result["typed"]]
        if verify and deadline_left(deadline_ms) > 0:
            try:
                result["field_value"] = focused_field(self.target())
                if result["field_value"] is not None:
                    result["verified"] = result["typed"] == len(text) and text == result["field_value"]
            except (RuntimeError, GLib.Error, dbus.DBusException, ImportError, TypeError) as exc:
                result["verification_error"] = str(exc)
        return result


def focused_field(window):
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi as A
    A.init()
    desktop = A.get_desktop(0)
    titles = {window["title"], *(p["title"] for p in window.get("popups", [])
                               if p["id"] == window.get("focused_id"))}
    until, count = time.monotonic()+2, 1600
    pending = [(desktop, 0)]
    while pending and count and time.monotonic() < until:
        node, depth = pending.pop()
        count -= 1
        if node is None or depth > 32:
            continue
        try:
            if depth == 2 and node.get_name() not in titles:
                continue
            if depth > 2:
                states = node.get_state_set()
                if states.contains(A.StateType.FOCUSED) and states.contains(A.StateType.EDITABLE):
                    if "password" in node.get_role_name():
                        return None
                    text = node.get_text_iface()
                    if text is not None:
                        return A.Text.get_text(text, 0, min(16384, A.Text.get_character_count(text)))
            pending.extend((node.get_child_at_index(i), depth+1)
                           for i in reversed(range(min(120, node.get_child_count()))))
        except (AttributeError, RuntimeError, GLib.Error):
            continue
    return None


def find_a11y(query, limit=8):
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    Atspi.init()
    needle = query.lower()
    hits = []

    def walk(node, depth=0):
        if depth > 16 or len(hits) >= limit:
            return
        try:
            name = node.get_name() or ""
            role = node.get_role_name() or ""
            comp = node.get_component()
        except Exception:
            return
        if needle in name.lower() and comp is not None:
            ext = comp.get_extents(Atspi.CoordType.SCREEN)
            if ext.width > 0 and ext.height > 0:
                hits.append({
                    "name": name,
                    "role": role,
                    "logical_x": int(ext.x),
                    "logical_y": int(ext.y),
                    "width": int(ext.width),
                    "height": int(ext.height),
                })
        try:
            count = node.get_child_count()
        except Exception:
            return
        for index in range(min(count, 80)):
            child = node.get_child_at_index(index)
            if child is not None:
                walk(child, depth + 1)

    walk(Atspi.get_desktop(0))
    return hits


def ocr_words(image_path, region=None, *, scale=1, timeout=15):
    bounded_int("ocr_scale", scale, 1, 3)
    left = top = 0
    source = str(image_path)
    data = None
    if region is not None or scale != 1:
        with Image.open(image_path) as image:
            bounds = (0, 0, *image.size)
            if region is not None:
                validate_capture_region(region, bounds)
                left, top = region[:2]
                image = image.crop(region)
            if scale != 1:
                if image.width * image.height * scale**2 > 27_000_000:
                    raise ValueError("OCR crop is too large for this scale; use a smaller region")
                image = ImageOps.autocontrast(image.convert("L"), cutoff=.25)
                image = image.resize((image.width*scale, image.height*scale), Image.Resampling.NEAREST)
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            data = buf.getvalue()
        source = "stdin"
    raw = subprocess.run(
        ["tesseract", source, "stdout", "tsv"],
        input=data, check=True, capture_output=True, timeout=timeout,
    ).stdout.decode()
    words = []
    for line in raw.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) < 12 or not cols[11].strip():
            continue
        conf = float(cols[10]) if cols[10] not in {"", "-1"} else -1
        if conf < 40:
            continue
        x, y, w, h = map(int, cols[6:10])
        words.append({
            "text": cols[11],
            "x": left + x//scale,
            "y": top + y//scale,
            "width": (x+w+scale-1)//scale - x//scale,
            "height": (y+h+scale-1)//scale - y//scale,
            "line": tuple(cols[1:5]),
            "confidence": conf,
        })
    return words


def find_ocr(query, image_path, limit=8, region=None, **options):
    words = ocr_words(image_path, region, **options)
    needle = query.lower()
    hits = []
    for word in words:
        if needle in word["text"].lower():
            hits.append(word)
        if len(hits) >= limit:
            break
    if not hits and " " in needle:
        # A phrase is words on one line, in order.
        for start in range(len(words)):
            if needle.split()[0] not in words[start]["text"].lower():
                continue
            chunk = [words[start]]
            for nxt in words[start + 1:]:
                if nxt["line"] != words[start]["line"]:
                    break
                chunk.append(nxt)
                phrase = " ".join(part["text"] for part in chunk).lower()
                if needle in phrase:
                    x0 = min(part["x"] for part in chunk)
                    y0 = min(part["y"] for part in chunk)
                    x1 = max(part["x"] + part["width"] for part in chunk)
                    y1 = max(part["y"] + part["height"] for part in chunk)
                    hits.append({"text": phrase, "x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
                    break
            if len(hits) >= limit:
                break
    return hits


def locate(query, region=None, ocr_scale=1, attached=False):
    bounded_int("ocr_scale", ocr_scale, 1, 3)
    query = " ".join(query.split())
    if not query:
        raise ValueError("query must not be empty")
    # An explicit crop skips the global tree, whose bounds can be unreliable.
    tree = find_a11y(query) if region is None and not attached else []
    if tree:
        scale = DESKTOP.scale()
        for hit in tree:
            hit["x"] = round(hit["logical_x"] * scale + hit["width"] * scale / 2)
            hit["y"] = round(hit["logical_y"] * scale + hit["height"] * scale / 2)
        return {"source": "a11y", "query": query, "hits": tree}
    shot = (DESKTOP.app_screenshot if attached else DESKTOP.screenshot)(lossless=ocr_scale > 1)
    words = find_ocr(query, shot["filepath"], region=region, scale=ocr_scale)
    if not words:
        return {"source": "none", "query": query, "screenshot": shot["filepath"], "hits": []}
    hits = []
    for word in words:
        hits.append({
            "name": word["text"],
            "x": word["x"] + word["width"] // 2,
            "y": word["y"] + word["height"] // 2,
            "width": word["width"],
            "height": word["height"],
        })
    return {"source": "ocr", "query": query, "screenshot": shot["filepath"], "hits": hits,
            **({"capture":shot["capture"]} if attached else {})}


DESKTOP = Desktop()
QUERY_PROPERTIES = {
    "query": {"type": "string", "minLength": 1},
    "region": {
        "type": "array", "items": {"type": "integer", "minimum": 0},
        "minItems": 4, "maxItems": 4,
        "description": "Optional screenshot crop [left, top, right, bottom]. Searches only this area via local OCR.",
    },
}
DEADLINE_PROPERTY = {"type": "integer", "minimum": 0,
                     "description": "Absolute Unix timestamp in milliseconds; do not dispatch input past it."}
IMAGE_REGION = {**QUERY_PROPERTIES["region"],
                "description": "Capture-relative pixel bounds [left, top, right, bottom]."}
OCR_SCALE = {"type": "integer", "minimum": 1, "maximum": 3,
             "description": "OCR scale: 1 uses original pixels; 2 or 3 enlarges with nearest-neighbor and boosts contrast."}
RETURN_IMAGE = {"type": "boolean", "description": "Include the resulting screenshot as inline image content (default true). Set false for text-only models or intermediate calls."}
OBSERVATION_PROPERTIES = {
    "ignore_regions": {"type": "array", "items": IMAGE_REGION},
    "observe": {"type": "boolean", "description": "Capture before and after input and compare the selected pixels."},
    "observe_region": {"anyOf": [IMAGE_REGION, {"type": "null"}],
                       "description": "Override the attachment's default region. Null watches the full capture."},
    "return_image": RETURN_IMAGE,
    "settle_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
    "wait_for_change_ms": {"type": "integer", "minimum": 0, "maximum": 5000,
                           "description": "Wait up to this many milliseconds for a visual change after settling."},
}
TOOLS = {
    "list_windows": {
        "description": "List GNOME windows and their exact IDs. Does not change focus.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "attach_window": {
        "description": "Bind input to a window. Optionally set its default observation crop in app screenshot pixels; omit to clear on reattachment.",
        "inputSchema": {"type": "object", "properties": {"window_id": {"type": "string"}, "observe_region": IMAGE_REGION},
                        "required": ["window_id"], "additionalProperties": False},
    },
    "detach_window": {
        "description": "Release the window binding and return to general desktop mode.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "app_screenshot": {
        "description": "Capture the attached window without focusing it. Returns source and capture metadata for app_click.",
        "inputSchema": {"type": "object", "properties": {"return_image": RETURN_IMAGE}, "additionalProperties": False},
    },
    "app_click": {
        "description": "Click relative to an app screenshot. Reports dispatch separately from optional visual outcome; cannot attest page receipt.",
        "inputSchema": {"type": "object", "properties": {
            "x": {"type": "number"}, "y": {"type": "number"},
            "capture": {"type": "object", "properties": {
            "window_id": {"type": "string"}, "region": QUERY_PROPERTIES["region"],
            }, "required": ["window_id", "region"], "additionalProperties": False},
            "mouse_button": {"enum": ["left", "middle", "right"]},
            "click_count": {"type": "integer", "minimum": 1, "maximum": 3},
            "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES,
        }, "required": ["x", "y", "capture"], "additionalProperties": False},
    },
    "click_query": {
        "description": "Click the center only if exactly one result matches. Use a region to scope OCR to the intended window. Does not attach Marionette.",
        "inputSchema": {
            "type": "object",
            "properties": {**QUERY_PROPERTIES, "ocr_scale": OCR_SCALE},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "find": {
        "description": "Find text via AT-SPI then local OCR, or use a screenshot region for scoped OCR. Results are in full screenshot pixels.",
        "inputSchema": {
            "type": "object",
            "properties": {**QUERY_PROPERTIES, "ocr_scale": OCR_SCALE},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    "get_screenshot": {
        "description": "Capture the desktop or a crop. Add origin_x and origin_y to crop-relative points before clicking.",
        "inputSchema": {"type": "object", "properties": {"region": QUERY_PROPERTIES["region"], "return_image": RETURN_IMAGE}, "additionalProperties": False},
    },
    "press_keys": {
        "description": "Send 1–32 key chords, optionally observing visual change. Supports ArrowUp-style aliases and optional scoped OCR.",
        "inputSchema": {
            "type": "object", "required": ["keys"], "additionalProperties": False,
            "properties": {
                "keys": {"type": "array", "minItems": 1, "maxItems": 32, "items": {"type": "string"}},
                "hold_ms": {"type": "number", "minimum": 0, "maximum": 500, "default": 45},
                "gap_ms": {"type": "number", "minimum": 0, "maximum": 2000, "default": 90,
                           "description": "Pause after each chord. Use 300-600 for turn-based or animated menus that drop fast input."},
                "deadline_ms": DEADLINE_PROPERTY,
                "region": IMAGE_REGION,
                "ocr_scale": OCR_SCALE,
                "expect_text": {"type": "string", "minLength": 1, "description": "OCR once after input. Region is optional when attached; required in desktop mode."},
                "stop_on_text": {"type": "string", "minLength": 1, "description": "OCR before and after each chord (max 8). Region is optional when attached; required in desktop mode."},
                **OBSERVATION_PROPERTIES,
            },
        },
    },
    "click": {
        "description": "Click the real desktop at screenshot pixel coordinates. Left button by default. Does not attach Marionette.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "mouse_button": {"type": "string", "enum": ["left", "middle", "right"]},
                "click_count": {"type": "integer", "minimum": 1},
                "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES,
            },
            "required": ["x", "y"],
            "additionalProperties": False,
        },
    },
    "nudge_pointer": {
        "description": "Move the pointer by a relative amount and optionally click where it then is. For applications that captured the pointer (a game or canvas under pointer lock, shown by its own drawn cursor): they ignore app_click's absolute position. Observe the application's cursor after each nudge.",
        "inputSchema": {
            "type": "object",
            "properties": {"dx": {"type": "number", "minimum": -4000, "maximum": 4000},
                           "dy": {"type": "number", "minimum": -4000, "maximum": 4000},
                           "steps": {"type": "integer", "minimum": 1, "maximum": 60,
                                     "description": "Split the motion into this many small moves (default 1); some applications drop one large jump."},
                           "button": {"enum": ["left", "right", "middle"]},
                           "count": {"type": "integer", "minimum": 1, "maximum": 3},
                           "deadline_ms": DEADLINE_PROPERTY},
            "required": ["dx", "dy"],
            "additionalProperties": False,
        },
    },
    "move": {
        "description": "Move the pointer to screenshot pixel coordinates on the real desktop.",
        "inputSchema": {
            "type": "object",
            "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
            "required": ["x", "y"],
            "additionalProperties": False,
        },
    },
    "press_key": {
        "description": "Press a key or chord on the real desktop, for example Return, ctrl+l, alt+Tab. Use canonical names or aliases from list_keys.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
    },
    "type_text": {
        "description": "Type paced keysyms without silently claiming receipt. Optionally read back a focused, non-password AT-SPI field.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "maxLength": 16384},
                           "gap_ms": {"type": "integer", "minimum": 0, "maximum": 250},
                           "hold_ms": {"type": "integer", "minimum": 0, "maximum": 250},
                           "deadline_ms": DEADLINE_PROPERTY, "verify": {"type": "boolean"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    "scroll": {
        "description": "Scroll the real desktop. Positive dy scrolls down.",
        "inputSchema": {
            "type": "object",
            "properties": {"dx": {"type": "number"}, "dy": {"type": "number"}},
            "additionalProperties": False,
        },
    },
}


def register_tool(name, description, properties, required=()):
    TOOLS[name] = {"description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False,
    }}

CHORD = {"type": "array", "maxItems": 4, "items": {"type": "string"}}
register_tool("input_sequence", "Run held chords and repeated taps across step boundaries.", {
    "steps": {"type": "array", "minItems": 1, "maxItems": 32, "items": {
        "type": "object", "required": ["hold", "duration_ms"], "additionalProperties": False,
        "properties": {"hold": CHORD, "duration_ms": {"type": "integer", "minimum": 1, "maximum": 5000},
                       "after_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
                       "tap": {"type": "object", "additionalProperties": False,
                               "required": ["keys", "every_ms", "hold_ms"], "properties": {
                                   "keys": {**CHORD, "minItems": 1}, "every_ms": {"type": "integer", "minimum": 1},
                                   "hold_ms": {"type": "integer", "minimum": 1}}}}}},
    "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES}, ("steps",))

LIVE_FEED_ID = {"type": "string", "minLength": 1}
LIVE_AGE = {"type": "integer", "minimum": 20, "maximum": 5000}
LIVE_RULE = {"type": "object", "additionalProperties": False,
             "required": ["name", "kind"], "properties": {
                 "name": {"type": "string", "minLength": 1, "maxLength": 80},
                 "kind": {"enum": ["dialog", "text", "still", "visual_change", "timeout"]},
                 "region": IMAGE_REGION,
                 "contains": {"type": "string", "maxLength": 128},
                 "when_dialog": {"type": "string", "minLength": 1, "maxLength": 128},
                 "transition": {"enum": ["appears", "disappears", "either"]},
                 "match_mode": {"enum": ["substring", "whole_word", "fuzzy"],
                                "description": "fuzzy: tolerate OCR misreads (stylised or pixel fonts); look-alike letters are folded and the best window must reach min_ratio."},
                 "min_ratio": {"type": "number", "minimum": 0.5, "maximum": 1,
                               "description": "fuzzy only: required similarity, default 0.72."},
                 "text_source": {"enum": ["ocr", "accessibility"]},
                 "after_ms": {"type": "integer", "minimum": 50, "maximum": 25000},
                 "threshold": {"type": "number", "exclusiveMinimum": 0, "maximum": 1,
                               "description": "Mean pixel difference of the region, 0-1 (default 0.045). A full scene cut is usually 0.05-0.2; values above 0.25 rarely fire."},
                 "compare": {"enum": ["previous", "baseline"],
                             "description": "visual_change only. previous (default): against the frame before, catches cuts and motion. baseline: against the picture when the rule was armed, catches fades and slow loads; use it on a region that is otherwise static."},
                 "region_space": {"type": "object", "additionalProperties": False, "required": ["region", "image_size"],
                                  "description": "Set when region was read off a returned live image instead of feed pixels: pass that result's region and image_size unchanged and the driver converts.",
                                  "properties": {"region": IMAGE_REGION,
                                                 "image_size": {"type": "array", "minItems": 2, "maxItems": 2,
                                                                "items": {"type": "integer", "minimum": 1}}}},
                 "still_ms": {"type": "integer", "minimum": 50, "maximum": 5000}}}
register_tool("open_feed", "Start an opt-in native PipeWire feed for the attached window. Does not focus it.", {
    "idle_ms": {"type": "integer", "minimum": 3000, "maximum": 300000}})
register_tool("close_feed", "Stop the session's live capture and pending watches.", {"feed": LIVE_FEED_ID}, ("feed",))
register_tool("frame_archive_stats", "Report this driver's asynchronous frame promotion queue and drop counts.", {})
register_tool("pads", "Virtual Linux kernel gamepads (/dev/uinput): start 1-4 pads, then send live presses, holds, releases, or stick positions to one or all pads. No timed scripts. Every dispatched command (skill_calls.log) and applied event (padK.log) is timestamped.", {
    "action": {"enum": ["start", "press", "status", "stop"]},
    "count": {"type": "integer", "minimum": 1, "maximum": 4, "description": "start: number of pads (consoles in the session)"},
    "dir": {"type": "string", "description": "start: folder for the stamped logs (default: a new temp folder)"},
    "commands": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "string"}, "description": "press: e.g. 'P2 press START 0.2', 'P3 down RIGHT', 'P3 up RIGHT', 'P1 stick 200 128'"},
}, ("action",))
register_tool("timer", "Start, read, or stop a named benchmark timer without capturing or sending input. Monotonic elapsed time; optional Unix deadline_ms for input tools.", {
    "action": {"enum": ["start", "status", "stop"]},
    "name": {"type": "string", "minLength": 1, "maxLength": 64},
    "duration_ms": {"type": "integer", "minimum": 1, "maximum": 86400000},
}, ("action",))
register_tool("latest_frame", "Read the newest complete live frame, with age and geometry generation. Never replays queued frames. Region is in feed pixels, not click coordinates.", {
    "feed": LIVE_FEED_ID, "region": IMAGE_REGION, "max_age_ms": LIVE_AGE, "return_image": RETURN_IMAGE,
    "max_width": {"type": "integer", "minimum": 96, "maximum": 960,
                  "description": "Width of the returned picture (default 960). Use 320-480 for routine checks: far cheaper to read."}},
    ("feed",))
BURST_OPTIONS = {"region": IMAGE_REGION, "layout": {"enum": ["2x2", "3x2"]},
                 "window_ms": {"type": "integer", "minimum": 200, "maximum": 3500},
                 "interval_ms": {"type": "integer", "minimum": 100, "maximum": 1500},
                 "diff": {"type": "boolean"}, "mode": {"enum": ["latest", "burst", "auto"]},
                 "enhance": {"enum": ["none", "legible"]}}
TOOLS["latest_frame"]["inputSchema"]["properties"]["view"] = {
    "type": "object", "additionalProperties": False, "properties": BURST_OPTIONS}
register_tool("burst_sheet", "Read recent live frames as one labeled image, collapsing similar consecutive samples.", {
    "feed": LIVE_FEED_ID, **BURST_OPTIONS}, ("feed",))
CLIP_OPTIONS = {
    "region": IMAGE_REGION,
    "window_ms": {"type": "integer", "minimum": 400, "maximum": 5000,
                  "description": "Lookback duration in milliseconds (default 3500, up to 5000)."},
    "max_width": {"type": "integer", "minimum": 128, "maximum": 960,
                  "description": "Video width in pixels (default 480; rounded to an even size for H.264)."},
    "fps": {"type": "integer", "minimum": 4, "maximum": 20,
            "description": "Playback frame rate matching real wall-clock pacing (default 10)."},
    "enhance": {"enum": ["none", "legible"]},
}
LIVE_CLIP = {
    "type": "object", "additionalProperties": False,
    "description": "Opt-in for video-capable vision models: also encode recent live history into a compact H.264 .mp4 in the shared cache and return its clip_path.",
    "properties": CLIP_OPTIONS,
}
register_tool("live_clip", "Encode recent live window history (up to 5 s) into a compact H.264 .mp4 in the shared screen cache. Opt-in for video-capable vision models: read the returned clip_path as video to observe motion, transitions, timing, and continuous UI feedback.", {
    "feed": LIVE_FEED_ID, **CLIP_OPTIONS}, ("feed",))
register_tool("watch", "Register local, named event rules against a window feed. No input is sent.", {
    "feed": LIVE_FEED_ID, "rules": {"type": "array", "items": LIVE_RULE, "minItems": 1, "maxItems": 8}},
    ("feed", "rules"))
register_tool("await_event", "Wait without polling for a named event. Returns what changed, optional latched evidence, and current frame metadata.", {
    "feed": LIVE_FEED_ID, "watch": LIVE_FEED_ID,
    "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 25000}, "return_image": RETURN_IMAGE,
    "view": {"type": "object", "additionalProperties": False, "properties": BURST_OPTIONS},
    "clip": LIVE_CLIP},
    ("feed", "watch"))
register_tool("unwatch", "Remove a watch and cancel its pending wait.", {
    "feed": LIVE_FEED_ID, "watch": LIVE_FEED_ID}, ("feed", "watch"))
LIVE_GUARD = {"type": "object", "additionalProperties": False,
              "required": ["feed", "seq", "generation"], "properties": {
                  "feed": LIVE_FEED_ID, "seq": {"type": "integer", "minimum": 1},
                  "generation": {"type": "integer", "minimum": 1}, "max_age_ms": LIVE_AGE,
                  "dialog_id": LIVE_FEED_ID, "require_region_stable": {"type": "boolean"},
                  "max_region_delta": {"type": "number", "minimum": 0, "maximum": 1}}}

CAPTURE_PROPERTY = TOOLS["app_click"]["inputSchema"]["properties"]["capture"]
CAPTURE_PROPERTY["properties"]["surfaces"] = {"type": "array", "items": {
    "type": "object", "properties": {"id": {"type": "string"}, "region": IMAGE_REGION},
    "required": ["id", "region"], "additionalProperties": False}}
FILE_PATH = {"type": "string", "minLength": 1, "description": "Absolute local file path; existing destinations are never overwritten."}
POINT = {"x": {"type": "number"}, "y": {"type": "number"}, "capture": CAPTURE_PROPERTY}
register_tool("read_popup", "Capture the attached window and its owned popups. Return OCR labels and bounds in the capture's click coordinate space.", {"return_image": RETURN_IMAGE})
register_tool("file_chooser", "Complete a focused GTK file chooser. Open selects an existing nonempty file; Save verifies the written file without overwriting.", {
    "mode": {"enum": ["open", "save"]}, "path": FILE_PATH, "deadline_ms": DEADLINE_PROPERTY,
}, ("mode", "path"))
register_tool("save_image", "Use the native context menu at the capture point, then complete the GTK Save Image As chooser.", {
    **POINT, "path": FILE_PATH, "deadline_ms": DEADLINE_PROPERTY,
}, ("x", "y", "capture", "path"))
register_tool("image_at_point", "Use native Copy Image Link at the selected point. Changes the clipboard without navigating. Public HTTP HEAD can report type and byte length; set metadata=false to skip the request.", {
    **POINT, "metadata": {"type": "boolean"}, "deadline_ms": DEADLINE_PROPERTY,
}, ("x", "y", "capture"))


register_tool("turn_state", "Read focus, visibility, deadline and optionally verify an application readiness cue by OCR, without sending input or refocusing.", {
    "deadline_ms": DEADLINE_PROPERTY,
    "return_image": RETURN_IMAGE,
    "ready_text": {"type": "string", "minLength": 1},
    "region": IMAGE_REGION,
})
register_tool("release_pointer_capture", "Hand focus to an explicit different window without sending Escape to the browser or page. Verifies compositor focus handoff, then detaches.", {
    "focus_window_id": {"type": "string", "minLength": 1},
}, ("focus_window_id",))
register_tool("hold_key", "Hold one key or chord for 1–5000 ms, releasing on exit or focus loss.", {
    "key": {"type": "string", "minLength": 1},
    "duration_ms": {"type": "integer", "minimum": 1, "maximum": 5000},
    "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES,
}, ("key", "duration_ms"))
register_tool("repeat_key", "Repeat one chord up to 32 times, or up to 8 with an OCR stop condition.", {
    "key": {"type": "string", "minLength": 1},
    "count": {"type": "integer", "minimum": 1, "maximum": 32},
    **{key: TOOLS["press_keys"]["inputSchema"]["properties"][key]
       for key in ("hold_ms", "gap_ms", "deadline_ms", "region", "stop_on_text", "ocr_scale")},
    **OBSERVATION_PROPERTIES,
}, ("key", "count"))
register_tool("broadcast_keys", "Send the same key sequence to several windows sequentially (each is focused, keys are held, then the next window). Re-attaches the previously attached window on exit.", {
    "window_ids": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 8},
    "keys": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 16},
    "hold_ms": {"type": "integer", "minimum": 20, "maximum": 1000},
    "gap_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
}, ("window_ids", "keys"))
register_tool("read_visible_text", "Capture and OCR visible text without a search query or input. Attach for window scope, or provide a region in desktop mode.", {
    "region": IMAGE_REGION, "ocr_scale": OCR_SCALE, "return_image": RETURN_IMAGE,
})
OBSERVABLE_ACTIONS = ("app_click", "click", "press_keys", "hold_key", "repeat_key")
register_tool("act_and_observe", "Run an input action once and independently report dispatch and observed visual change.", {
    "action": {"enum": list(OBSERVABLE_ACTIONS)},
    "arguments": {"type": "object"},
    "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES,
}, ("action", "arguments"))
for live_action in ("act_and_observe", "app_click", "press_keys", "hold_key", "repeat_key"):
    TOOLS[live_action]["inputSchema"]["properties"]["live_guard"] = LIVE_GUARD

LIVE_ACTION = {"type": "object", "additionalProperties": False, "properties": {
    "key": {"type": "string", "minLength": 1, "maxLength": 80},
    "hold_ms": {"type": "integer", "minimum": 0, "maximum": 2000},
    "focus_id": LIVE_FEED_ID,
    "click": {"type": "object", "properties": POINT, "required": ["x", "y", "capture"],
              "additionalProperties": False}}}
LIVE_JOB_MS = {"type": "integer", "minimum": 100, "maximum": 600000,
               "description": "Up to ten minutes. A long job is steered with update_live_job and read with live_job_status / latest_frame while it runs."}
LIVE_HELD = {"type": "array", "maxItems": 4, "items": {"type": "string", "minLength": 1, "maxLength": 20},
             "description": "Keys kept down for the whole job (for example a movement direction) while the actions tap other keys. Released when the job ends, is cancelled or loses focus."}
register_tool("start_reflex", "Run attached-window actions in a loop until a watched condition fires (up to ten minutes). Returns a watch for completion. Steer it with update_live_job, read it with live_job_status, cancel with cancel_live_job.", {
    "feed": LIVE_FEED_ID, "actions": {"type": "array", "items": LIVE_ACTION, "minItems": 1, "maxItems": 4},
    "stop": LIVE_RULE, "max_duration_ms": LIVE_JOB_MS,
    "stop_any": {"type": "array", "items": LIVE_RULE, "minItems": 1, "maxItems": 3},
    "max_repeats": {"type": "integer", "minimum": 1, "maximum": 100000},
    "interval_ms": {"type": "integer", "minimum": 30, "maximum": 2000},
    "held": LIVE_HELD,
    "pause_while": {**LIVE_RULE, "description": "A visual_change rule with compare:'baseline', armed when the job starts. While its region differs from that baseline the job sends nothing and releases held keys; it resumes when the region looks like the baseline again. Use it for a HUD or prompt that disappears during cutscenes, so input stops there and continues afterwards."},
    "deadline_ms": DEADLINE_PROPERTY,
}, ("feed", "actions", "stop", "max_duration_ms", "max_repeats"))
LIVE_LOOK = {"type": "object", "additionalProperties": False,
             "description": "Also return the newest frame with this reply (one call instead of two). max_width 96-960 (default 480): a small picture is much cheaper to read.",
             "properties": {"region": IMAGE_REGION, "max_width": {"type": "integer", "minimum": 96, "maximum": 960}}}
LIVE_TRACK = {"type": "object", "additionalProperties": False,
              "description": "Keep a visual feature at a target position. In 'region' (a band of the window) the pixels that look like the 'sample' box (same colour within 'tolerance') are found; their horizontal centre is compared with 'target' (0 left .. 1 right, default 0.5). Left of target taps left_key, right of target taps right_key, longer the larger the error.",
              "properties": {
                  "region": IMAGE_REGION, "sample": IMAGE_REGION,
                  "region_space": {"type": "object", "additionalProperties": False, "required": ["region", "image_size"],
                                   "description": "Set when region and sample were measured on a returned picture: that result's region and image_size.",
                                   "properties": {"region": IMAGE_REGION, "image_size": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer", "minimum": 1}}}},
                  "left_key": {"type": "string", "minLength": 1, "maxLength": 20},
                  "right_key": {"type": "string", "minLength": 1, "maxLength": 20},
                  "tolerance": {"type": "number", "minimum": 0.01, "maximum": 0.6, "description": "Colour distance that still counts as a match, 0-1 (default 0.12)."},
                  "target": {"type": "number", "minimum": 0, "maximum": 1},
                  "deadband": {"type": "number", "minimum": 0, "maximum": 0.5, "description": "Error ignored around the target (default 0.05)."},
                  "gain": {"type": "number", "minimum": 0.1, "maximum": 20, "description": "Share of each period the key is held per unit of error (default 3)."},
                  "period_ms": {"type": "integer", "minimum": 20, "maximum": 500, "description": "Length of one control cycle (default 60)."},
                  "ease_keys": {"type": "array", "maxItems": 4, "items": {"type": "string", "minLength": 1, "maxLength": 20},
                                "description": "Held keys to let go of while the error is above ease_above (for example the accelerator in a sharp bend), and whenever nothing matches."},
                  "ease_above": {"type": "number", "minimum": 0, "maximum": 1},
                  "min_coverage": {"type": "number", "minimum": 0, "maximum": 0.9},
                  "max_coverage": {"type": "number", "minimum": 0.1, "maximum": 1,
                                   "description": "A reading that fills more of the band than this is blind (everything looks alike), not centred: no steering, ease off. Default 0.92."},
                  "measure": {"enum": ["colour", "edges"],
                              "description": "colour (default): centre of the pixels that match the sample. edges: walk outward from the sample's column until the brightness steps, and take the middle of that span; use it with a thin band where the lane and its surroundings share a colour but are divided by a line or kerb."},
                  "edge_threshold": {"type": "number", "minimum": 0.01, "maximum": 0.9, "description": "edges: brightness step that counts as an edge, 0-1 (default 0.06)."},
                  "stuck": {"type": "object", "additionalProperties": False, "required": ["keys"],
                            "description": "Recovery when the band stops changing for still_ms (default 1500): everything is released and these keys are held for hold_ms (default 1200), then the loop resumes.",
                            "properties": {"keys": {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "string", "minLength": 1, "maxLength": 20}},
                                           "still_ms": {"type": "integer", "minimum": 300, "maximum": 10000},
                                           "hold_ms": {"type": "integer", "minimum": 100, "maximum": 5000}}}}}
register_tool("track_probe", "Measure a track rule on the newest frame without sending input: position, error, coverage, and a picture of the band with the matching pixels tinted. Tune a rule here before start_tracker.", {
    "feed": LIVE_FEED_ID, "track": LIVE_TRACK, "return_image": RETURN_IMAGE}, ("feed", "track"))
register_tool("start_tracker", "Run a local closed loop that reacts to every fresh frame (tens of milliseconds): taps two keys to keep a visual feature at a target, while 'held' keys stay down. For steering, following and balancing tasks the model is too slow to do by looking. Steer it with update_live_job, read it with live_job_status, cancel with cancel_live_job.", {
    "feed": LIVE_FEED_ID, "track": LIVE_TRACK, "held": LIVE_HELD,
    "stop": LIVE_RULE, "stop_any": {"type": "array", "items": LIVE_RULE, "minItems": 1, "maxItems": 3},
    "max_duration_ms": LIVE_JOB_MS, "deadline_ms": DEADLINE_PROPERTY,
}, ("feed", "track", "max_duration_ms"))
register_tool("wait_for", "Arm rules, optionally press keys, and wait for the first rule to fire, in one call. The rules are armed before the keys are sent, so a quick transition is not missed; the watch is removed afterwards. Returns the event and the newest frame.", {
    "feed": LIVE_FEED_ID, "rules": {"type": "array", "items": LIVE_RULE, "minItems": 1, "maxItems": 8},
    "keys": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "string"}},
    "hold_ms": {"type": "number", "minimum": 0, "maximum": 500}, "gap_ms": {"type": "number", "minimum": 0, "maximum": 2000},
    "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 25000},
    "look": LIVE_LOOK, "clip": LIVE_CLIP, "return_image": RETURN_IMAGE,
}, ("feed", "rules"))
register_tool("update_live_job", "Change a running reflex without stopping it: replace its action loop, its held keys or its interval. Takes effect at the next iteration; stop conditions are unchanged.", {
    "feed": LIVE_FEED_ID, "job": LIVE_FEED_ID,
    "actions": {"type": "array", "items": LIVE_ACTION, "minItems": 1, "maxItems": 4},
    "held": LIVE_HELD,
    "interval_ms": {"type": "integer", "minimum": 30, "maximum": 2000},
    "track": {**LIVE_TRACK, "description": "For a tracker job: the fields to change (others keep their values)."},
    "look": LIVE_LOOK, "clip": LIVE_CLIP,
}, ("feed", "job"))
register_tool("live_job_status", "Progress of the active live job: iterations, actions sent, elapsed and remaining time, current actions and held keys; a tracker also reports its latest reading. Sends nothing.", {
    "feed": LIVE_FEED_ID, "look": LIVE_LOOK, "clip": LIVE_CLIP}, ("feed",))
register_tool("start_checked_chain", "Dispatch one action per step and advance only after its expected live condition is observed.", {
    "feed": LIVE_FEED_ID, "max_duration_ms": LIVE_JOB_MS,
    "deadline_ms": DEADLINE_PROPERTY,
    "steps": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
        "type": "object", "additionalProperties": False, "required": ["action", "expect", "timeout_ms"],
        "properties": {"action": LIVE_ACTION, "expect": LIVE_RULE,
                       "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 8000}}}},
}, ("feed", "steps", "max_duration_ms"))
register_tool("cancel_live_job", "Cancel the active live job and release its pressed keys.", {
    "feed": LIVE_FEED_ID, "job": LIVE_FEED_ID}, ("feed", "job"))

register_tool("inspect_ui", "Merge visible AT-SPI, OCR and visual candidates. Returns numbered elements, marked screenshot and incremental change regions for the attached window.", {
    "return_image": RETURN_IMAGE,
    "previous_frame": {"type": "string"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 160},
})
register_tool("zoom_ui", "Lossless native-resolution crop of the latest UI frame. Specify a region or element number; optional enlargement does not add native detail.", {
    "return_image": RETURN_IMAGE,
    "frame": {"type": "string"}, "region": IMAGE_REGION,
    "element": {"type": "integer", "minimum": 1},
    "factor": {"type": "integer", "minimum": 1, "maximum": 3},
}, ("frame",))
register_tool("click_ui", "Click a numbered element from the latest UI frame after verifying its pixels and window geometry have not changed.", {
    "frame": {"type": "string"}, "element": {"type": "integer", "minimum": 1},
    "deadline_ms": DEADLINE_PROPERTY, **OBSERVATION_PROPERTIES,
}, ("frame", "element"))

UI_FRAMES = {}
register_tool("list_keys","List shared key names, aliases, game controls and chord syntax.",{})
register_tool("launch_app", "Start an executable with separate arguments; list newly opened windows.", {
    "command":{"type":"string","minLength":1}, "args":{"type":"array","items":{"type":"string"}},
    "cwd":{"type":"string"}, "env":{"type":"object","additionalProperties":{"type":"string"}},
    "wait_window_ms":{"type":"integer","minimum":0,"maximum":30000}}, ("command",))
register_tool("close_window", "Ask the exact window to close. Report any confirmation dialog.", {
    "window_id":{"type":"string"}, "wait_ms":{"type":"integer","minimum":0,"maximum":10000}}, ("window_id",))
register_tool("guard_status", "Report GNOME's headed guard and seat activity without input. The only person check: call it once when you want to know; other tools never check for a person.", {})
TOOLS["attach_window"]["inputSchema"]["properties"]["follow_app"] = {"type":"boolean"}
register_tool("restore_window", "Explicitly unminimize the named window.", {
    "window_id": {"type": "string"}}, ("window_id",))
DRAG_POINTS = {"x0": {"type": "number"}, "y0": {"type": "number"}, "x1": {"type": "number"}, "y1": {"type": "number"},
               "mouse_button": {"enum": ["left", "middle", "right"]},
               "steps": {"type": "integer", "minimum": 1, "maximum": 60,
                         "description": "Small moves between the ends (default 12); some applications miss one jump."},
               "hold_ms": {"type": "integer", "minimum": 0, "maximum": 2000,
                           "description": "Time held at the start before moving (default 120)."},
               "deadline_ms": DEADLINE_PROPERTY}
register_tool("app_drag", "Press at (x0, y0) of an app screenshot, move to (x1, y1) and release: drag a label, slider, "
              "splitter or canvas object. Pass the screenshot's capture unchanged, as for app_click. The button is "
              "always released. Reports dispatch, not what the application did: look again after.",
              {**DRAG_POINTS, "capture": CAPTURE_PROPERTY, **OBSERVATION_PROPERTIES},
              ("x0", "y0", "x1", "y1", "capture"))
register_tool("drag", "Desktop mode: press at (x0, y0), move to (x1, y1) and release, in desktop screenshot pixels. "
              "Attached to a window, use app_drag.", DRAG_POINTS, ("x0", "y0", "x1", "y1"))
INPUT_TOOLS = {"app_drag", "drag", "input_sequence", "act_and_observe", "press_keys", "hold_key", "repeat_key", "press_key",
               "type_text", "move", "nudge_pointer", "scroll", "click", "app_click", "click_query",
               "click_ui", "file_chooser", "save_image", "image_at_point", "broadcast_keys",
               "release_pointer_capture", "start_tracker", "start_checked_chain", "start_reflex",
               "update_live_job", "wait_for", "restore_window", "launch_app", "close_window"}
for _tool in INPUT_TOOLS:
    TOOLS[_tool]["inputSchema"]["properties"]["yield_to_user"] = {"type": "boolean", "default": True}

FRACTION_TOOLS = set("attach_window find get_screenshot click move nudge_pointer app_click click_query "
                     "save_image image_at_point turn_state read_visible_text zoom_ui click_ui input_sequence "
                     "act_and_observe press_keys hold_key repeat_key latest_frame burst_sheet live_clip watch await_event "
                     "start_reflex start_checked_chain wait_for start_tracker track_probe update_live_job live_job_status".split())

def fraction_schema(schema):
    if isinstance(schema,list):
        return [fraction_schema(s) for s in schema]
    if not isinstance(schema,dict):
        return schema
    out = {k:fraction_schema(v) if k not in ("capture","region_space") else v for k,v in schema.items()}
    if out.get("minItems")==4 and out.get("maxItems")==4 and out.get("items",{}).get("type")=="integer":
        out["items"] = {**out["items"],"type":"number"}
    return out

for _tool in FRACTION_TOOLS:
    spec = TOOLS[_tool]
    spec["inputSchema"] = fraction_schema(spec["inputSchema"])
    spec["inputSchema"]["properties"]["space"] = {"enum":["pixel","window_fraction"]}


def save_ui_image(image):
    data = io.BytesIO()
    image.save(data, format="WEBP", lossless=True, method=2)
    return str(store_screenshot(SHOT_DIR, f"desktop-aetherioncu{time.time_ns()}.webp", data.getbuffer()))


CONTROL_ROLES = {"button", "push button", "toggle button", "check box", "checkbox",
                 "radio button", "link", "entry", "text box", "combo box", "menu",
                 "menu item", "check menu item", "radio menu item", "page tab",
                 "slider", "spin button", "switch", "password text", "list item", "icon"}


def a11y_candidates(shot, window):
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    Atspi.init()
    width, height, scale = shot["width"], shot["height"], shot["scale"]
    bounds = [0, 0, width, height]
    result = []
    remaining = 1200
    cutoff = time.monotonic() + 1.35

    def rect(node):
        ext = node.get_component().get_extents(Atspi.CoordType.SCREEN)
        return [ext.x, ext.y, ext.x+ext.width, ext.y+ext.height]

    def map_box(raw, mapping):
        factor, origin = mapping
        return [round((v-origin[i % 2])*factor) for i, v in enumerate(raw)]

    def walk(node, depth=0, mapping=None):
        nonlocal remaining
        if node is None or depth > 20 or remaining <= 0 or time.monotonic() >= cutoff:
            return
        remaining -= 1
        try:
            role = node.get_role_name()
            if depth == 2:
                raw = rect(node)
                states = node.get_state_set()
                name = node.get_name() or ""
                active = states.contains(Atspi.StateType.ACTIVE)
                if not active and (not name or name != window["title"]):
                    return
                # Wayland AT-SPI origins can differ from compositor origins
                # even at the same scale. Anchor descendants to their frame.
                factor, error = min(((f, abs((raw[2]-raw[0])*f-width) +
                                         abs((raw[3]-raw[1])*f-height))
                                     for f in (scale, 1)), key=lambda pair: pair[1])
                if error > max(36, (width+height)*.025):
                    return
                mapping = factor, raw[:2]
            if mapping is not None and role in CONTROL_ROLES:
                states = node.get_state_set()
                if states.contains(Atspi.StateType.SHOWING):
                    raw = map_box(rect(node), mapping)
                    box = ui.intersection(raw, bounds)
                    if ui.area(box) and ui.area(box) >= .60 * ui.area(raw):
                        result.append(ui.candidate(box, "atspi", role, node.get_name() or "",
                                                   .90, states.contains(Atspi.StateType.SENSITIVE)))
            for i in range(min(node.get_child_count(), 160)):
                if remaining <= 0 or time.monotonic() >= cutoff:
                    break
                walk(node.get_child_at_index(i), depth+1, mapping)
        except (AttributeError, GLib.Error, RuntimeError):
            return

    walk(Atspi.get_desktop(0))
    return result


def inspect_ui(scope, previous_frame=None, limit=160):
    bounded_int("limit", limit, 1, 160)
    previous = UI_FRAMES.get(scope)
    if previous_frame is not None and (not previous or previous_frame != previous["frame"]):
        raise ValueError("previous_frame must be the latest UI frame in this session")
    shot = DESKTOP.app_screenshot(lossless=True)
    window = DESKTOP.target()
    bounds = [0, 0, shot["width"], shot["height"]]
    old = previous if (previous_frame and previous["shot"]["capture"] == shot["capture"]) else None
    if old and not Path(old["shot"]["filepath"]).is_file():
        old = None
    errors = {}
    with Image.open(shot["filepath"]) as image:
        if old:
            with Image.open(old["shot"]["filepath"]) as before:
                changes = ui.change_regions(before, image)
        else:
            changes = [bounds]
        scan = [ui.expand(box, 56, bounds) for box in changes] if old else [bounds]
        if old and scan:
            # Reprocess complete elements intersected by the changed tiles.
            for item in old["pixels"]:
                if any(ui.touches(item["box"], box) for box in scan):
                    scan.append(ui.expand(item["box"], 16, bounds))
            scan = ui.coalesce(scan)
        reused = [i for i in old["pixels"] if not any(ui.touches(i["box"], r) for r in scan)] if old else []
        pixels = list(reused)
        for region in scan:
            pixels.extend(ui.visual_candidates(image, region))
            try:
                pixels.extend(ui.text_candidates(ocr_words(shot["filepath"], region)))
            except (OSError, subprocess.SubprocessError) as exc:
                errors["ocr"] = str(exc)
        try:
            semantic = a11y_candidates(shot, window)
        except (ValueError, ImportError, GLib.Error) as exc:
            semantic = []
            errors["atspi"] = str(exc)
        elements, next_id = ui.merge(semantic + pixels, old["elements"] if old else (),
                                     old["next_id"] if old else 1, limit)
        overlay = save_ui_image(ui.marks(image, elements))
    frame = secrets.token_hex(12)
    if len(UI_FRAMES) >= 32 and scope not in UI_FRAMES:
        UI_FRAMES.pop(next(iter(UI_FRAMES)))
    UI_FRAMES[scope] = dict(frame=frame, shot=shot, elements=elements, next_id=next_id,
                            pixels=pixels)
    return dict(frame=frame, screenshot=shot, marks_path=overlay, incremental=bool(old),
                change_regions=changes, scanned_regions=scan, reused_pixel_candidates=len(reused),
                errors=errors, elements=[
                    {**{k: e[k] for k in ("id","box","role","label","confidence","clickable","sources")},
                     "label": e["label"] or "Unlabeled " + e["role"]} for e in elements])


def current_ui_frame(scope, token):
    data = UI_FRAMES.get(scope)
    if not data or data["frame"] != token or data["shot"]["capture"]["window_id"] != DESKTOP.window_id:
        raise ValueError("Inspect this attached window again; the UI frame is stale")
    return data


def numbered_element(data, ident):
    item = next((e for e in data["elements"] if e["id"] == ident), None)
    if not item:
        raise ValueError("Element number is not in this frame")
    return item


def zoom_ui(scope, frame, region=None, element=None, factor=1):
    bounded_int("factor", factor, 1, 3)
    if (region is None) == (element is None):
        raise ValueError("Specify exactly one of region or element")
    data = current_ui_frame(scope, frame)
    with Image.open(data["shot"]["filepath"]) as image:
        if element is not None:
            region = ui.expand(numbered_element(data, element)["box"], 16, [0, 0, *image.size])
        x, y, right, bottom = region
        if not (0 <= x < right <= image.width and 0 <= y < bottom <= image.height):
            raise ValueError("Zoom region must be inside the capture")
        crop = image.crop(region)
        native = crop.size
        if ui.area(region) * factor**2 > 18_000_000:
            raise ValueError("Crop is too large at this enlargement")
        if factor != 1:
            crop = crop.resize((native[0]*factor, native[1]*factor), Image.Resampling.LANCZOS)
        return dict(filepath=save_ui_image(crop), region=region, native_size=native, size=crop.size,
                    frame=frame, factor=factor)


def click_ui(scope, args):
    data = current_ui_frame(scope, args["frame"])
    item = numbered_element(data, args["element"])
    if not item["clickable"]:
        raise ValueError("This element is not marked as a click target")
    deadline = args.get("deadline_ms")
    validate_deadline(deadline)
    if deadline_left(deadline) <= 0:
        return {"clicks_sent": 0, "stop_reason": "deadline"}
    fresh = DESKTOP.app_screenshot(lossless=True)
    if fresh["capture"] != data["shot"]["capture"]:
        raise ValueError("Window geometry changed; inspect again")
    box = item["box"]
    with Image.open(fresh["filepath"]) as now, Image.open(data["shot"]["filepath"]) as before:
        if ui.change_regions(before.crop(box), now.crop(box)):
            raise ValueError("Element appearance changed; inspect again before clicking")
    x, y = (box[0]+box[2])//2, (box[1]+box[3])//2
    return observed_action(lambda: DESKTOP.app_click(x, y, fresh["capture"], deadline_ms=deadline), args, scope)


def until_ui(deadline, check, message):
    while deadline_left(deadline) > 0:
        result = check()
        if result:
            return result
        time.sleep(min(.12, max(0, deadline_left(deadline))))
    raise TimeoutError(message)


def popup_capture(deadline=None):
    state = DESKTOP.inspect()
    shot = DESKTOP.app_screenshot(activate=False, timeout_ms=max(1, int(min(5, deadline_left(deadline))*1000)))
    labels = []
    targets = list(zip(state.get("popups", []), shot["capture"].get("surfaces", [])[1:]))
    if not targets and chooser_dialog(state):
        targets = [(state, {"id": state["id"], "region": shot["capture"]["region"]})]
    for popup, surface in targets:
        if popup["id"] != surface["id"]:
            raise RuntimeError("Popup geometry changed during inspection")
        box = [v-shot["capture"]["region"][i%2] for i,v in enumerate(surface["region"])]
        words = ocr_words(shot["filepath"], box, timeout=max(.001, min(5, deadline_left(deadline))))
        for line in ui.text_candidates(words):
            labels.append({"label": line["label"], "box": line["box"], "confidence": line["confidence"],
                           "popup_id": popup["id"], "source": "ocr"})
    return {"screenshot": shot, "popups": state.get("popups", []), "labels": labels,
            "owned_popup_support": "popups" in state}


def press_checked(key, deadline):
    if not DESKTOP.press_key(key, hold_ms=35, deadline_ms=deadline)["sent"]:
        raise TimeoutError("File or image operation reached its deadline")


def enter_field(text, deadline, *, require_readback=False):
    press_checked("ctrl+a", deadline)
    reply = DESKTOP.type_text(text, deadline_ms=deadline, verify=require_readback)
    if reply["typed"] != len(text) or (require_readback and reply["field_value"] != text):
        raise RuntimeError("Field entry could not be verified; no confirmation sent")
    return reply


def chooser_dialog(window):
    dialogs = [p for p in window.get("popups", []) if p["id"] == window.get("focused_id")
               and gtk_chooser_accessible(p)]
    if len(dialogs) == 1:
        return dialogs[0]
    if window["focused"] and gtk_chooser_accessible(window):
        return window
    return None


def chooser_nodes(title):
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi as A
    A.init()
    root = A.get_desktop(0)
    pending = [(root, 0)]
    cutoff = time.monotonic()+2
    seen = 0
    while pending and seen < 1400 and time.monotonic() < cutoff:
        node, depth = pending.pop()
        seen += 1
        if node is None:
            continue
        if depth == 1 and "gtk" not in (node.get_toolkit_name() or "").casefold():
            continue
        if depth == 2 and node.get_name() != title:
            continue
        if depth >= 2:
            yield A, node
        if depth < 32:
            pending.extend((node.get_child_at_index(k), depth+1)
                           for k in reversed(range(min(100, node.get_child_count()))))


def chooser_controls(dialog, filename=None):
    selected, buttons = False, {}
    for A, node in chooser_nodes(dialog["title"]):
        name, role = node.get_name(), node.get_role_name()
        states = node.get_state_set()
        if not states.contains(A.StateType.SHOWING):
            continue
        if filename and states.contains(A.StateType.SELECTED) and name in (filename, filename+". File"):
            selected = True
        if role == "button" and name and states.contains(A.StateType.SENSITIVE):
            buttons.setdefault(name.casefold(), []).append(node)
            if (node.get_description() or "").casefold() == "edit file name":
                buttons.setdefault("@filename-editor", []).append(node)
    return selected, buttons


def activate_chooser_button(buttons, labels):
    matches = [node for label in labels for node in buttons.get(label, [])]
    if len(matches) != 1:
        return False
    action = matches[0].get_action_iface()
    DESKTOP.check_input()
    return bool(action and action.get_n_actions() == 1 and action.do_action(0))


def gtk_chooser_accessible(window):
    """Compatibility for a chooser explicitly attached as its own window."""
    if not window["title"]:
        return False
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi as A
    A.init()
    root = A.get_desktop(0)
    for i in range(root.get_child_count()):
        app = root.get_child_at_index(i)
        if "gtk" not in (app.get_toolkit_name() or "").casefold():
            continue
        for j in range(app.get_child_count()):
            node = app.get_child_at_index(j)
            if node.get_name() != window["title"]:
                continue
            if node.get_role_name() == "file chooser":
                return True
            # The GTK4 portal chooser presents as a frame.
            pending, seen, labels = [(node, 0)], 0, set()
            while pending and seen < 650:
                child, depth = pending.pop()
                seen += 1
                if child is None:
                    continue
                label = child.get_name()
                role = child.get_role_name()
                if role in ("button", "list") and label:
                    labels.add(label.casefold())
                if "sidebar" in labels and labels & {"open", "select", "save"}:
                    return True
                if depth < 22:
                    pending.extend((child.get_child_at_index(k), depth+1)
                                   for k in reversed(range(min(45, child.get_child_count()))))
    return False


def local_file(path, mode):
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("File chooser paths cannot contain control characters")
    path = Path(path)
    if not path.is_absolute() or path.name in ("", ".", ".."):
        raise ValueError("Provide an absolute local file path")
    if mode == "open":
        if not path.is_file() or path.stat().st_size <= 0:
            raise ValueError("Open requires an existing nonempty file")
    elif mode == "save":
        if os.path.lexists(path) or not path.parent.is_dir():
            raise ValueError("Save requires an existing parent and a new destination")
    else:
        raise ValueError("Expected open or save")
    return path


def file_chooser(path, mode, deadline_ms=None):
    path = local_file(path, mode)
    validate_deadline(deadline_ms)
    end = min(deadline_ms if deadline_ms is not None else math.inf, time.time()*1000+25000)
    state = DESKTOP.target()
    dialog = chooser_dialog(state)
    if not dialog:
        raise RuntimeError("Focus the attached window's GTK file chooser first")
    ident = dialog["id"]

    def same_dialog():
        current = DESKTOP.target()
        if current.get("focused_id") not in (None, ident) or (
                current["id"] != ident and not any(p["id"] == ident for p in current.get("popups", []))):
            raise RuntimeError("File chooser lost focus; no confirmation sent")

    def closed():
        windows = DESKTOP.window_request("list")
        return not any(w["id"] == ident or any(p["id"] == ident for p in w.get("popups", [])) for w in windows)

    def location(value):
        same_dialog()
        press_checked("ctrl+l", end)
        time.sleep(.15)
        enter_field(value, end, require_readback=True)
        same_dialog()
        press_checked("Return", end)

    if mode == "open":
        location(str(path))
        def select_or_closed():
            if closed():
                return True
            same_dialog()
            selected, buttons = chooser_controls(dialog, path.name)
            if not selected:
                return False
            same_dialog()
            return activate_chooser_button(buttons, ("select", "open"))
        until_ui(end, select_or_closed, "The chooser did not select the requested file")
        until_ui(end, closed, "Open dialog did not close; selection was not verified")
        return {"path": str(path), "mode": mode, "dialog_closed": True, "bytes": path.stat().st_size}

    # Give the application the final path, not a temporary path it might
    # keep as the document's location for subsequent saves.
    folder = str(path.parent.resolve())
    if folder == "/":
        raise ValueError("Choose a destination inside a named folder")
    location_text = folder.rstrip("/") + "/"
    location(location_text)
    def ready_folder():
        same_dialog()
        _, buttons = chooser_controls(dialog)
        return buttons if Path(folder).name.casefold() in buttons else None
    buttons = until_ui(end, ready_folder, "Save chooser did not navigate to the destination folder")
    if focused_field(DESKTOP.target()) in (None, location_text):
        same_dialog()
        if not activate_chooser_button(buttons, ("@filename-editor",)):
            press_checked("alt+n", end)
        until_ui(end, lambda: focused_field(DESKTOP.target()) not in (None, location_text),
                 "GTK filename field is not exposed or focused")
    same_dialog()
    enter_field(path.name, end, require_readback=True)
    same_dialog()
    local_file(str(path), "save")
    press_checked("Return", end)
    def save_or_closed():
        if closed():
            return True
        same_dialog()
        _, buttons = chooser_controls(dialog)
        rename = buttons.get("@filename-editor", [])
        if len(rename) == 1 and rename[0].get_name() == path.name:
            same_dialog()
            local_file(str(path), "save")
            return activate_chooser_button(buttons, ("save",))
        return False
    until_ui(end, save_or_closed, "GTK did not confirm the requested save filename")
    until_ui(end, closed, "Save dialog did not close")
    size = until_ui(end, lambda: path.stat().st_size if not path.is_symlink() and path.is_file() else 0,
                    "GTK dialog closed but saved no nonempty file at the selected path")
    return {"path": str(path), "mode": mode, "dialog_closed": True, "bytes": size}


def image_menu(x, y, capture, labels, deadline):
    state = DESKTOP.target()
    if "popups" not in state:
        raise RuntimeError("Reload the Aetherion GNOME bridge for owned popup support")
    if state["popups"]:
        raise RuntimeError("Close existing popups before opening an image menu")
    click = DESKTOP.app_click(x, y, capture, "right", deadline_ms=deadline)
    if click["clicks_sent"] != 1:
        raise RuntimeError("Context click was not dispatched")
    def menu():
        current = DESKTOP.target()
        return any(not p["dialog"] for p in current.get("popups", []))
    until_ui(deadline, menu, "No compositor-owned context menu became available")
    view = popup_capture(deadline)
    matches = [row for row in view["labels"] if row["label"].strip(".… ").casefold() in labels]
    if len(matches) != 1:
        raise RuntimeError("Native image command was not found unambiguously in the context menu")
    a,b,c,d = matches[0]["box"]
    click = DESKTOP.app_click((a+c)//2, (b+d)//2, view["screenshot"]["capture"], deadline_ms=deadline)
    if click["clicks_sent"] != 1:
        raise RuntimeError("Native image command was not dispatched")


def clipboard_text(window_id):
    key = Path(f"/run/user/{os.getuid()}/aetherion-window-bridge.key")
    return str(DESKTOP.bus.call_blocking(
        "org.gnome.Shell", "/org/aetherion/ComputerUse", "org.aetherion.ComputerUse",
        "ClipboardText", "ss", (key.read_text(), window_id), timeout=3))


def image_metadata(url, deadline):
    parsed = urlsplit(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        return {"content_type": None, "bytes": None, "metadata_status": "not_public_http"}
    host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host) or port not in (80, 443):
        return {"content_type": None, "bytes": None, "metadata_status": "unsupported_host"}
    # Do not follow redirects or proxies, and pin the checked public address.
    timeout = min(4, deadline_left(deadline))
    if timeout <= 0:
        raise TimeoutError("Image metadata deadline expired")
    if re.fullmatch(r"[0-9.]+", host):
        addresses = [host] if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host) else []
    else:
        resolved = subprocess.run(["getent", "ahostsv4", host], text=True, capture_output=True, timeout=timeout)
        addresses = [line.split()[0] for line in resolved.stdout.splitlines() if line.split()]
    def public(address):
        try:
            ip = ipaddress.IPv4Address(address)
            return ip.is_global and not ip.is_multicast and not ip.is_reserved
        except ValueError:
            return False
    ip = next((address for address in addresses if public(address)), None)
    if not ip:
        return {"content_type": None, "bytes": None, "metadata_status": "not_public_http"}
    timeout = min(4, deadline_left(deadline))
    if timeout <= 0:
        raise TimeoutError("Image metadata deadline expired")
    reply = subprocess.run(["curl", "-q", "--silent", "--show-error", "--head", "--noproxy", "*",
                            "--resolve", f"{host}:{port}:{ip}", "--max-time", str(timeout), "--", url],
                           text=True, capture_output=True, check=True, timeout=timeout+.3)
    status = re.match(r"HTTP/\S+ (\d{3})", reply.stdout)
    if not status or not status[1].startswith("2"):
        return {"content_type": None, "bytes": None, "metadata_status": status[1] if status else "unavailable"}
    headers = dict((k.strip().lower(), v.strip()) for line in reply.stdout.splitlines()
                   if ":" in line for k,v in [line.split(":",1)])
    length = headers.get("content-length", "")
    return {"content_type": headers.get("content-type"), "bytes": int(length) if length.isascii() and length.isdecimal() else None,
            "metadata_status": "head"}


def observed_action(action, args, scope=None):
    options = {key: args[key] for key in OBSERVATION_PROPERTIES
               if key in args and key not in ("observe", "return_image")}
    if args.get("observe") or options:
        default = OBSERVATION_DEFAULTS.get(scope) if DESKTOP.window_id else None
        if default is not None and "observe_region" not in options:
            options["observe_region"], options["expected_size"] = default
        result = DESKTOP.act_and_observe(action, deadline_ms=args.get("deadline_ms"), **options)
        if result["input"] is not None:
            # Keep legacy dispatch fields (including OCR) at their original paths.
            status = result.pop("stop_reason")
            result = {**result["input"], **result, "observation_stop_reason": status}
        return result
    return action()


def window_lifecycle(name, args, scope):
    launch = name == "launch_app"
    wait = bounded_int("wait_ms", args.get("wait_window_ms",5000) if launch else args.get("wait_ms",3000),
                       0, 30000 if launch else 10000)
    def windows():
        return call_tool("list_windows",{},scope)
    before = {w["id"]:w for w in windows()}  # also enforces unlocked GNOME session
    DESKTOP.check_input()
    start = live.now()
    if launch:
        cmd, argv, env = args["command"], args.get("args",[]), args.get("env",{})
        if not isinstance(cmd,str) or not isinstance(argv,list) or not all(isinstance(a,str) for a in argv):
            raise ValueError("Provide an executable and separate string arguments")
        if not isinstance(env,dict) or not all(isinstance(v,str) for v in env.values()):
            raise ValueError("env values must be strings")
        process = subprocess.Popen([cmd,*argv], cwd=args.get("cwd"), env={**os.environ,**env},
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True)
        threading.Thread(target=process.wait, daemon=True).start()
        result = {"command":cmd,"args":argv,"env":args.get("env"),"pid":process.pid}
    else:
        ident = args["window_id"]
        if ident not in before:
            raise agnostic.StopInput("window_gone")
        target = before[ident]
        if target.get("minimized",not target["visible"]) or target["covered"]:
            raise agnostic.StopInput("target_covered" if target["covered"] else "target_minimized")
        try:
            DESKTOP.window_request("close",ident)
        except dbus.DBusException as exc:
            if "Unknown window operation" in str(exc):
                raise ExtensionNeeded("close_window needs the updated GNOME extension") from exc
            raise
        result = {"window_id":ident}
    while True:
        current = windows()
        new = [w for w in current if w["id"] not in before]
        if not launch:
            new = [w for w in new if w.get("app_key")==target.get("app_key") or
                   (target.get("pid") and w.get("pid")==target["pid"])]
            result["closed"] = not any(w["id"]==ident and w["visible"] for w in current)
            if result["closed"] and DESKTOP.window_id == ident:
                call_tool("detach_window",{},scope)
        remaining = start+wait-live.now()
        if new or result.get("closed") or remaining <= 0:
            return {**result,"new_windows":new,"elapsed_ms":live.now()-start}
        time.sleep(min(remaining,80)/1000)


def call_tool(name, args, scope=None):
    if name == "list_keys":
        return agnostic.SHARED_KEYS.copy()
    if "space" in args:
        args = dict(args)
        space = args.pop("space")
        if space not in ("pixel","window_fraction") or name not in FRACTION_TOOLS:
            raise ValueError("unsupported coordinate space")
        if space == "window_fraction":
            ident = args["window_id"] if name == "attach_window" else DESKTOP.window_id
            if not ident:
                raise ValueError("window_fraction requires an attachment")
            state = DESKTOP.window_request("inspect",ident)
            geometry = {**state,"covered":False}
            capture = DESKTOP.capture_geometry(geometry)
            l,t,r,b = capture["region"]
            args = agnostic.fractions(args,(r-l,b-t),nudge=name=="nudge_pointer")
            if name == "click":
                name, args["capture"] = "app_click", capture
            elif name == "act_and_observe" and args["action"]=="click":
                args["action"] = "app_click"
                args["arguments"]["capture"] = capture
            elif name == "move":
                current = DESKTOP.target(activate=True)
                _, boxes = DESKTOP.surface_geometry(current)
                x,y = l+args["x"], t+args["y"]
                if capture!=DESKTOP.capture_geometry(current) or not any(a<=x<c and b<=y<d for a,b,c,d in boxes):
                    raise ValueError("point no longer inside the target")
                return DESKTOP.move(x,y)
            elif name == "click_query":
                found = locate(args["query"],args.get("region"),args.get("ocr_scale",1),True)
                if len(found["hits"])==1:
                    hit = found["hits"][0]
                    found["clicked"] = DESKTOP.app_click(hit["x"],hit["y"],found["capture"])
                return found
            elif name == "get_screenshot":
                shot = DESKTOP.app_screenshot()
                if shot["capture"] != capture:
                    raise ValueError("Window changed before capture")
                if "region" in args:
                    a,b,c,d = args["region"]
                    with Image.open(shot["filepath"]) as img:
                        shot.update(filepath=save_ui_image(img.crop((a,b,c,d))),width=c-a,height=d-b,
                                    origin_x=l+a,origin_y=t+b)
                    shot.pop("capture")  # a desktop crop isn't a click token
                return shot
    if name in ("launch_app","close_window"):
        return window_lifecycle(name,args,scope)
    if name == "guard_status":
        user = DESKTOP.user_state(ask=True)
        try:
            DESKTOP.window_request("list")  # authorization rejects lock screen, greeter, overview and shell modal
            block = None
        except (RuntimeError,dbus.DBusException) as exc:
            block = str(exc)
        return {"machine":os.uname().nodename,"input_desktop":"GNOME","local_time":time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "headed_blocks":[],"inside_block":block,"headed_allowed_now":block is None,
                "exception":None,"exception_note":"No time-of-day guard","user":user,
                "user_idle_seconds":None if user["idle_ms"] is None else user["idle_ms"]/1000}
    if "live_guard" in args and name != "act_and_observe":
        if name not in {"app_click", "press_keys", "hold_key", "repeat_key"}:
            raise ValueError("Live guards are supported only on attached input actions")
        if not DESKTOP.window_id:
            return {"input": None, "stop_reason": "stale", "reason": "No live window is attached"}
        guard = args["live_guard"]
        clean = {k: v for k, v in args.items() if k != "live_guard"}
        # Guard at the actual input boundary, after any pre-input screenshot.
        previous = DESKTOP.input_guard
        DESKTOP.input_guard = lambda state: guard_input(scope, guard, state)
        try:
            return call_tool(name, clean, scope)
        except StaleLiveFrame as exc:
            return {"input": None, "stop_reason": "stale", "reason": str(exc)}
        finally:
            DESKTOP.input_guard = previous
    if name == "read_popup":
        return popup_capture()
    if name == "file_chooser":
        return file_chooser(**args)
    if name in ("save_image", "image_at_point"):
        deadline = args.get("deadline_ms")
        validate_deadline(deadline)
        deadline = min(deadline if deadline is not None else math.inf, time.time()*1000+30000)
        if name == "save_image":
            local_file(args["path"], "save")
            image_menu(args["x"], args["y"], args["capture"], {"save image as"}, deadline)
            until_ui(deadline, lambda: chooser_dialog(DESKTOP.target()), "No owned GTK save chooser appeared")
            return file_chooser(args["path"], "save", deadline)
        state = DESKTOP.target()
        if "popups" not in state:
            raise RuntimeError("Reload the Aetherion GNOME bridge for clipboard support")
        original = clipboard_text(state["focused_id"])
        image_menu(args["x"], args["y"], args["capture"], {"copy image link", "copy image address"}, deadline)
        def copied():
            state = DESKTOP.target()
            if state.get("popups"):
                return None
            value = clipboard_text(state["focused_id"])
            return value if value != original and urlsplit(value).scheme in ("http", "https", "data", "blob", "file") else None
        url = until_ui(deadline, copied, "No new image URL appeared on the clipboard")
        result = {"url": url, "content_type": None, "bytes": None, "metadata_status": "not_requested"}
        if args.get("metadata", True):
            try:
                result.update(image_metadata(url, deadline))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                result.update(metadata_status="unavailable", metadata_error=str(exc))
        return result
    if name == "inspect_ui":
        return inspect_ui(scope, **{k: v for k, v in args.items() if k != "return_image"})
    if name == "zoom_ui":
        return zoom_ui(scope, **{k: v for k, v in args.items() if k != "return_image"})
    if name == "click_ui":
        return click_ui(scope, args)
    if name == "act_and_observe":
        action = args["action"]
        if action not in OBSERVABLE_ACTIONS:
            raise ValueError("Unsupported input action")
        action_args = dict(args["arguments"])
        if action_args.keys() & (OBSERVATION_PROPERTIES.keys() | {"deadline_ms", "live_guard"}):
            raise ValueError("Pass observation and deadline options at the outer level")
        options = {key: value for key, value in args.items() if key not in ("action", "arguments")}
        run = lambda: call_tool(action, {**action_args, **options, "observe": True}, scope)
        deadline = args.get("deadline_ms")
        validate_deadline(deadline)
        return run()
    if name == "list_windows":
        return [{**w, "app_key": agnostic.app_key(w)} for w in DESKTOP.window_request("list")]
    if name == "restore_window":
        try:
            return DESKTOP.window_request("restore", args["window_id"])
        except dbus.DBusException as exc:
            if "Unknown window operation" in str(exc):
                raise ValueError("restore_window needs the updated GNOME extension") from exc
            raise
    if name == "broadcast_keys":
        previous, hold, gap = DESKTOP.window_id, args.get("hold_ms", 150), args.get("gap_ms", 250)
        old_yield = DESKTOP.yield_to_user
        DESKTOP.yield_to_user = True
        sent = []
        stop = None
        try:
            for ident in args["window_ids"]:
                DESKTOP.window_id = ident
                row = {"window_id":ident,"sent":0}
                sent.append(row)
                attempted = False
                try:
                    DESKTOP.broadcast_focus()
                    for i, key in enumerate(args["keys"]):
                        DESKTOP.check_input()
                        DESKTOP.check_target(require_focus=True)
                        attempted = True
                        receipt = DESKTOP.press_key(key, hold_ms=hold)
                        if not receipt["sent"]:
                            raise agnostic.StopInput(receipt["stop_reason"])
                        row["sent"] += 1
                        if gap and i+1 < len(args["keys"]):
                            end = time.monotonic()+gap/1000
                            while (left := end-time.monotonic()) > 0:
                                time.sleep(min(left,.02))
                                DESKTOP.check_input()
                                DESKTOP.check_target(require_focus=True)
                except agnostic.StopInput as exc:
                    row["error"] = str(exc)
                    if str(exc) in ("user_active","key_release_failed"):
                        stop = str(exc)
                        break
                except Exception as exc:
                    row["error"] = str(exc)[:160]
                finally:
                    if attempted:
                        # Mutter's NotifyKeyboardKeysym(False) returns when the
                        # release is queued, before XWayland delivers it. Keep
                        # this window selected through the handoff interval,
                        # also when press_key's finally released an aborted chord.
                        time.sleep(.05)
                if DESKTOP.user_state()["active"]:
                    stop = "user_active"
                    break
        finally:
            DESKTOP.window_id = previous
            if previous and not stop:
                try:
                    if previous in args["window_ids"]:
                        DESKTOP.broadcast_focus()
                    else:
                        DESKTOP.target(activate=True)
                except agnostic.StopInput as exc:
                    if str(exc) == "user_active":
                        stop = str(exc)
                except Exception: pass
            DESKTOP.yield_to_user = old_yield
        return {"windows": sent, "keys": args["keys"], **({"stop_reason":stop} if stop else {})}
    if name == "attach_window":
        previous = DESKTOP.window_id
        DESKTOP.window_id = args["window_id"]
        try:
            state = DESKTOP.inspect()
            region = args.get("observe_region")
            if region is not None:
                bounds = DESKTOP.app_region({**state, "covered":False})
                validate_capture_region(region, bounds)
                OBSERVATION_DEFAULTS[scope] = (region, (bounds[2]-bounds[0], bounds[3]-bounds[1]))
            else:
                OBSERVATION_DEFAULTS.pop(scope, None)
            if previous != DESKTOP.window_id:
                LIVE.close(scope, "attachment_changed")
            follow_window(scope, state if args.get("follow_app") else None)
            return {**state, "observe_region": region}
        except Exception:
            DESKTOP.window_id = previous
            raise
    if name == "detach_window":
        follow_window(scope, None)
        LIVE.close(scope, "detached")
        DESKTOP.window_id = None
        OBSERVATION_DEFAULTS.pop(scope, None)
        return {"mode": "desktop"}
    if name == "app_screenshot":
        return DESKTOP.app_screenshot()
    if name == "app_click":
        return observed_action(lambda: DESKTOP.app_click(
            args["x"], args["y"], args["capture"], args.get("mouse_button", "left"),
            args.get("click_count", 1), deadline_ms=args.get("deadline_ms")), args, scope)
    if name == "app_drag":
        return observed_action(lambda: DESKTOP.app_drag(
            args["x0"], args["y0"], args["x1"], args["y1"], args["capture"], args.get("mouse_button", "left"),
            args.get("steps", 12), args.get("hold_ms", 120), deadline_ms=args.get("deadline_ms")), args, scope)
    if DESKTOP.window_id and name in ("click", "move", "click_query", "drag"):
        raise RuntimeError("Use app_click or app_drag while attached, or detach explicitly for desktop pointer input")
    if name == "drag":
        return DESKTOP.drag(args["x0"], args["y0"], args["x1"], args["y1"], args.get("mouse_button", "left"),
                            args.get("steps", 12), args.get("hold_ms", 120), deadline_ms=args.get("deadline_ms"))
    if name == "find":
        return locate(args["query"], args.get("region"), args.get("ocr_scale", 1), bool(DESKTOP.window_id))
    if name == "click_query":
        found = locate(args["query"], args.get("region"), args.get("ocr_scale", 1))
        if len(found["hits"]) != 1:
            return found
        hit = found["hits"][0]
        clicked = DESKTOP.click(hit["x"], hit["y"])
        return {**found, "clicked": clicked}
    if name == "get_screenshot":
        return DESKTOP.screenshot(args.get("region"))
    if name in ("input_sequence", "press_keys", "hold_key", "repeat_key"):
        action = getattr(DESKTOP, name)
        result = observed_action(lambda: action(**{
            key: value for key, value in args.items() if key not in OBSERVATION_PROPERTIES
        }), args, scope)
        if name == "input_sequence":
            result.setdefault("steps_done", 0)
            result.setdefault("timeline", [])
        return result
    if name == "click":
        return observed_action(lambda: DESKTOP.click(
            args["x"], args["y"], args.get("mouse_button", "left"), args.get("click_count", 1),
            deadline_ms=args.get("deadline_ms")), args, scope)
    if name == "turn_state":
        result = DESKTOP.turn_state(**{k: v for k, v in args.items() if k != "return_image"})
        default = OBSERVATION_DEFAULTS.get(scope) if DESKTOP.window_id else None
        return {**result, "observe_region": default[0] if default else None}
    if name == "release_pointer_capture":
        return DESKTOP.release_pointer_capture(args["focus_window_id"])
    if name == "read_visible_text":
        region = args.get("region")
        if not DESKTOP.window_id and region is None:
            raise ValueError("Attach a window or provide a desktop region")
        scale = args.get("ocr_scale", 2 if region else 1)
        bounded_int("ocr_scale", scale, 1, 3)
        shot = (DESKTOP.app_screenshot(lossless=scale > 1) if DESKTOP.window_id
                else DESKTOP.screenshot(region, lossless=scale > 1))
        words = ocr_words(shot["filepath"], region if DESKTOP.window_id else None, scale=scale)
        lines = {}
        for word in words:
            lines.setdefault(word["line"], []).append(word["text"])
        return {"text": "\n".join(" ".join(line) for line in lines.values()), "screenshot": shot,
                "ocr_scale": scale, "word_count": len(words),
                "mean_confidence": round(sum(w["confidence"] for w in words) / len(words), 1) if words else None}
    if name == "move":
        return DESKTOP.move(args["x"], args["y"])
    if name == "nudge_pointer":
        if DESKTOP.window_id:
            DESKTOP.target(activate=True)
        return DESKTOP.nudge(args["dx"], args["dy"], args.get("button"), args.get("count", 1),
                             args.get("steps", 1), args.get("deadline_ms"))
    if name == "press_key":
        if DESKTOP.window_id:
            DESKTOP.target(activate=True)
        return DESKTOP.press_key(args["key"])
    if name == "type_text":
        return DESKTOP.type_text(**args)
    if name == "scroll":
        return DESKTOP.scroll(args.get("dx", 0), args.get("dy", 0))
    raise ValueError(f"unknown tool: {name}")


CALL_SCOPES = {}
FOLLOW = {}
REPLACED = {}


def follow_window(scope, state):
    old = FOLLOW.pop(scope, None)
    if old:
        old.set()
    if state is None:
        return
    monitor = agnostic.Follow(state, DESKTOP.window_request("list"))
    cancel = FOLLOW[scope] = threading.Event()

    def watch():
        nonlocal monitor
        desk = Desktop()
        while not cancel.wait(.20):
            try:
                windows = desk.window_request("list")
            except Exception:
                return  # cannot establish when it closed
            match = monitor.poll(windows, time.monotonic())
            if match is False:
                return
            if match:
                with DESKTOP_LOCK:
                    if cancel.is_set() or ATTACHMENTS.get(scope) != monitor.window["id"]:
                        return
                    LIVE.close(scope, "window_replaced")
                    OBSERVATION_DEFAULTS.pop(scope, None)
                    REPLACED[scope] = {"old": monitor.window["id"], "new": match["id"], "title": match["title"]}
                    ATTACHMENTS[scope] = match["id"]
                    monitor = agnostic.Follow(match, windows)
    threading.Thread(target=watch, daemon=True).start()


def reply(msg_id, result):
    if "content" in result and msg_id in CALL_SCOPES:
        scope = CALL_SCOPES.pop(msg_id)
        if not hasattr(LIVE_LOCAL, "reporter"):
            LIVE_LOCAL.reporter = Desktop()
        desk = LIVE_LOCAL.reporter
        state = {"user": desk.user_state(), "target": None} if PRESENCE else {"target": None}
        ident = ATTACHMENTS.get(scope)
        if ident:
            try:
                w = desk.window_request("inspect", ident)
                state["target"] = target_summary(w)
                if w.get("covered") and "covered_by" not in w:
                    state["target"]["covered_by"] = legacy_cover_titles(w, desk.window_request("list"))
            except Exception:
                pass
        block = result["content"][0]
        try:
            body = json.loads(block["text"])
        except ValueError:
            body = {"error": block["text"]}
        extra = {"state": state}
        replacement = REPLACED.pop(scope, None)
        if replacement:
            extra["window_replaced"] = replacement
        if isinstance(body, dict):
            block["text"] = json.dumps({**body, **extra})
            result["structuredContent"] = {**body, **extra}   # clients that read only structuredContent receive the full payload
        else:  # list_windows has historically returned a bare JSON list
            result["content"].append({"type":"text", "text":json.dumps(extra)})
            result["structuredContent"] = {"result": body, **extra}   # structuredContent must be an object: the list goes under "result"
    with OUTPUT_LOCK:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
        sys.stdout.flush()


def error(msg_id, message):
    with OUTPUT_LOCK:
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": message},
        }) + "\n")
        sys.stdout.flush()


ATTACHMENTS = {}


class ExtensionNeeded(RuntimeError):
    pass


def legacy_cover_titles(target, windows):
    """Old get_window_actors list is not a promised stacking order. A
    focused intersecting window or an uncovered intersecting window is
    positive evidence; don't invent a title for an ambiguous occluder."""
    family = [target, *target.get("popups", [])]
    ids = {p["id"] for p in family}
    def overlaps(a,b):
        x,y,w,h = a
        u,v,s,t = b
        return x < u+s and u < x+w and y < v+t and v < y+h
    titles = []
    for w in windows:
        if not w["visible"] or w["id"] in ids or (w["covered"] and not w["focused"]):
            continue
        for p in [w, *w.get("popups", [])]:
            if p["id"] not in ids and any(overlaps(p["rect"], q["rect"]) for q in family):
                titles.append(p.get("title") or "(untitled)")
    return list(dict.fromkeys(titles)) or ["(unknown)"]


def target_summary(w):
    return {"window_id": w["id"], "focused": w["focused"],
            "minimized": w.get("minimized", not w["visible"]),
            "covered_by": w.get("covered_by", ["(unknown)"] if w.get("covered") else [])}
OBSERVATION_DEFAULTS = {}
OUTPUT_LOCK = threading.Lock()
WAIT_LOCK = threading.Lock()
WAITERS = {}
LIVE_LOCAL = threading.local()


def inspect_live_window(window):
    if not hasattr(LIVE_LOCAL, "desktop"):
        LIVE_LOCAL.desktop = Desktop()
    return LIVE_LOCAL.desktop.window_request("inspect", window)


LIVE = live.Feeds(inspect_live_window)
LIVE_TOOLS = {"open_feed", "close_feed", "latest_frame", "burst_sheet", "live_clip", "watch", "unwatch",
              "await_event", "start_reflex", "start_checked_chain", "cancel_live_job", "frame_archive_stats",
              "update_live_job", "live_job_status", "track_probe", "start_tracker", "wait_for",
              "timer", "pads"}
TIMERS = {}


def benchmark_timer(scope, action, name="benchmark", duration_ms=None):
    if not isinstance(name, str) or not name.strip() or len(name) > 64:
        raise ValueError("Provide a nonempty timer name of at most 64 characters")
    if action not in {"start", "status", "stop"}:
        raise ValueError("Unknown timer action")
    if duration_ms is not None:
        if action != "start":
            raise ValueError("duration_ms is only accepted on start")
        bounded_int("duration_ms", duration_ms, 1, 86_400_000)
    now = live.now()
    key = (scope, name)
    timer = TIMERS.get(key)
    if action == "start":
        if (timer and timer["stopped"] is None and
                (timer["duration_ms"] is None or now - timer["start"] < timer["duration_ms"])):
            raise ValueError("Timer is already running; stop it before restarting")
        if timer is None and len(TIMERS) >= 256:
            for old, value in list(TIMERS.items()):
                if value["stopped"] is not None or (value["duration_ms"] is not None and
                        now - value["start"] >= value["duration_ms"]):
                    del TIMERS[old]
                    break
            else:
                raise ValueError("Timer limit reached; stop an unused timer")
        unix = time.time_ns() // 1_000_000
        timer = TIMERS[key] = {"start": now, "started_at_ms": unix,
                               "duration_ms": duration_ms, "stopped": None}
    if timer is None:
        return {"name": name, "status": "not_found"}
    if action == "stop" and timer["stopped"] is None:
        timer["stopped"] = now
    elapsed = (timer["stopped"] if timer["stopped"] is not None else now) - timer["start"]
    duration = timer["duration_ms"]
    remaining = max(0, duration - elapsed) if duration is not None else None
    return {"name": name, "status": ("stopped" if timer["stopped"] is not None else
                                    "expired" if remaining == 0 else "running"),
            "elapsed_ms": elapsed, "remaining_ms": remaining, "duration_ms": duration,
            "started_at_ms": timer["started_at_ms"],
            "deadline_ms": timer["started_at_ms"] + duration if duration is not None else None}
DESKTOP_LOCK = threading.RLock()


class StaleLiveFrame(RuntimeError):
    pass


def guard_input(scope, guard, state):
    try:
        feed = LIVE.get(scope, guard["feed"])
    except ValueError as exc:
        raise StaleLiveFrame(str(exc)) from exc
    if feed.window != state["id"] or not state["focused"] or not state["visible"]:
        raise StaleLiveFrame("Live window no longer matches the focused attachment")
    max_age = bounded_int("max_age_ms", guard.get("max_age_ms", 500), 20, 5000)
    with feed.cv:
        stamp = next((t for seq, gen, t in reversed(feed.stamps)
                      if seq == guard["seq"] and gen == guard["generation"]), None)
        geometry = (tuple(state["rect"]), tuple(state["screen"]), state.get("monitors"))
        if (not feed.frame or guard["generation"] != feed.generation or geometry != feed.geometry
                or stamp is None or live.now() - stamp > max_age):
            raise StaleLiveFrame("Decision frame is missing, expired, or its geometry changed")
        present = {p["id"] for p in state.get("popups", []) if p.get("dialog")}
        if "dialog_id" in guard and guard["dialog_id"] not in present:
            raise StaleLiveFrame("Expected dialog is no longer open")
        if "dialog_id" not in guard and present:
            raise StaleLiveFrame("An owned dialog is now open; inspect it first")
        if guard.get("require_region_stable"):
            observed = feed.decisions.get((guard["seq"], guard["generation"]))
            if not observed:
                raise StaleLiveFrame("Read a live image before using a visual guard")
            region, baseline = observed
            current = live.signature(feed.frame.image, region)
            limit = guard.get("max_region_delta", .035)
            if not 0 <= limit <= 1:
                raise ValueError("max_region_delta must be in [0, 1]")
            if live.visual_delta(baseline, current) > limit:
                raise StaleLiveFrame("The observed region changed before input")


def live_content(result, image=None):
    content = [{"type": "text", "text": json.dumps(result)}]
    if image:
        data, size, _ = image
        result["image_size"] = list(size)
        result["image_bytes"] = len(data)
        content[0]["text"] = json.dumps(result)
        content.append({"type": "image", "mimeType": "image/jpeg",
                        "data": base64.b64encode(data).decode("ascii")})
    return {"content": content}


def feed_view(feed, options, frame=None):
    options = dict(options)
    for name, lo, hi in (("window_ms", 200, 3500), ("interval_ms", 100, 1500)):
        if name in options:
            bounded_int(name, options[name], lo, hi)
    if options.get("layout", "2x2") not in {"2x2", "3x2"} or options.get("mode", "burst") not in {
            "latest", "burst", "auto"} or options.get("enhance", "none") not in {"none", "legible"}:
        raise ValueError("Invalid live view layout, mode, or enhance option")
    with feed.cv:
        frame = frame or feed.frame
        history = tuple(feed.history)
        metadata = feed.metadata(frame)
    if frame is None or feed.stop.is_set():
        return metadata, None
    if not options.get("region"):
        options["region"] = metadata.get("window_region_hint")
    info, image = live.burst(history, frame, **options)
    with feed.cv:
        if feed.stop.is_set() or frame.generation != feed.generation:
            return {**feed.metadata(), "status": "stale"}, None
    return {**metadata, **info, "region": options.get("region")}, image


def feed_clip(feed, options, frame=None):
    options = dict(options)
    for name, lo, hi in (("window_ms", 400, 5000), ("max_width", 128, 960), ("fps", 4, 20)):
        if name in options:
            bounded_int(name, options[name], lo, hi)
    if options.get("enhance", "none") not in {"none", "legible"}:
        raise ValueError("Invalid clip enhance option")
    with feed.cv:
        frame = frame or feed.frame
        history = tuple(feed.history)
        metadata = feed.metadata(frame)
    if frame is None or feed.stop.is_set():
        return metadata
    if not options.get("region"):
        options["region"] = metadata.get("window_region_hint")
    info, mp4_bytes = live.video_clip(history, frame, str(SHOT_DIR), **options)
    with feed.cv:
        if feed.stop.is_set() or frame.generation != feed.generation:
            return {**feed.metadata(), "status": "stale"}
    out = store_screenshot(SHOT_DIR, f"clip-aetherioncu{time.time_ns()}.mp4", mp4_bytes)
    feed.remember_decision(frame, options.get("region"))
    result = {**metadata, **info, "region": options.get("region"), "clip_path": str(out)}
    if os.environ.get("AETHERION_CU_INLINE_CLIP") == "1":
        result["_clip_b64"] = base64.b64encode(mp4_bytes).decode("ascii")
    return result


def clip_summary(feed, clip_opts):
    full = feed_clip(feed, clip_opts)
    if "clip_path" not in full:
        return {"status": full.get("status", "unavailable")}
    return {k: full[k] for k in ("clip_path", "region", "source_frames", "encoded_frames",
                                 "span_ms", "fps", "seq_start", "seq_end", "video_size",
                                 "video_bytes", "build_ms", "_clip_b64") if k in full}


def feed_rule(rule):
    """A rule whose region was measured on a returned image, converted to feed pixels."""
    space = rule.get("region_space")
    if space is None:
        return rule
    if "region" not in rule:
        raise ValueError("region_space needs a region to convert")
    left, top, right, bottom = space["region"]
    width, height = space["image_size"]
    if right <= left or bottom <= top:
        raise ValueError("region_space.region is not a valid crop")
    x0, y0, x1, y1 = rule["region"]
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError(f"region {rule['region']} is outside the {width}x{height} image named in region_space")
    sx, sy = (right - left) / width, (bottom - top) / height
    out = {k: v for k, v in rule.items() if k != "region_space"}
    out["region"] = [left + math.floor(x0 * sx), top + math.floor(y0 * sy),
                     left + math.ceil(x1 * sx), top + math.ceil(y1 * sy)]
    return out


def feed_rules(args):
    """Convert every rule in a watch / reflex / checked-chain request in place."""
    if "rules" in args:
        args["rules"] = [feed_rule(r) for r in args["rules"]]
    if "stop" in args:
        args["stop"] = feed_rule(args["stop"])
    if "stop_any" in args:
        args["stop_any"] = [feed_rule(r) for r in args["stop_any"]]
    if "pause_while" in args:
        args["pause_while"] = feed_rule(args["pause_while"])
    for step in args.get("steps", []):
        if "expect" in step:
            step["expect"] = feed_rule(step["expect"])


def watch_report(feed, watch, wait_ms=0):
    """Per-rule measurements, after giving the first OCR pass a moment. Caller holds feed.cv."""
    until = live.now() + wait_ms
    while not watch.baseline_ready and live.now() < until and not feed.stop.is_set():
        feed.cv.wait(max(.01, (until - live.now()) / 1000))
    rules, warnings = watch.rule_state(), []
    for row in rules:
        if row["kind"] != "text" or not row.get("contains"):
            continue
        if row["text_at_registration"] is None:
            warnings.append(f"{row['rule']}: the first OCR pass has not finished; text_at_registration is unknown")
        elif row["transition"] == "disappears" and row["contains_at_registration"] is False:
            warnings.append(f"{row['rule']}: OCR does not read {row['contains']!r} in this region now "
                            f"(it reads {row['text_at_registration']!r}), so its disappearance cannot be seen. "
                            "Check the region, or use a visual_change rule with compare:'baseline'.")
        elif row["transition"] == "appears" and row["contains_at_registration"]:
            warnings.append(f"{row['rule']}: {row['contains']!r} is already present; the rule fires only when it appears again after leaving")
    return {"rules": rules, **({"warnings": warnings} if warnings else {})}


def register_feed_watch(feed, rules):
    # Caller holds feed.cv. The detector never shares mutable rule state.
    if feed.stop.is_set() or not feed.frame:
        raise ValueError("Live feed is not ready; check latest_frame")
    if len(feed.watches) >= 6:
        raise ValueError("Watch limit reached; unwatch completed subscriptions")
    watch = live.Watch(rules)
    for rule in rules:
        live.crop(feed.frame.image, rule.get("region"))
    watch.prime(feed.frame, feed.dialogs)
    ident = secrets.token_urlsafe(18)
    feed.watches[ident] = watch
    feed.watch_revision += 1
    feed.cv.notify_all()
    return ident, watch


def promote_frame(feed, frame, category, **extra):
    if not frame:
        return None
    with feed.cv:
        if feed.stop.is_set() or frame.generation != feed.generation:
            return None
        region = feed.metadata(frame)["window_region_hint"]
    return ARCHIVE.enqueue(category, live.crop(frame.image, region), {
        "feed": feed.id, "window_id": feed.window, "frame_seq": frame.seq,
        "generation": frame.generation, "arrival_ms": frame.arrival_ms,
        **extra})


class JobStop(Exception):
    pass


def track_spec(spec, frame):
    """A track rule in feed pixels, validated against the frame."""
    spec = dict(spec)
    space = spec.pop("region_space", None)
    if space is not None:
        for key in ("region", "sample"):
            if key in spec:
                spec[key] = feed_rule({"name": key, "kind": "still", "region": spec[key], "region_space": space})["region"]
    return tracker.validate(spec, frame.image.width, frame.image.height)


def look_image(feed, look):
    """The newest frame as a small picture, for replies that carry a look."""
    with feed.cv:
        frame = feed.frame
        hint = feed.metadata(frame).get("window_region_hint") if frame else None
    if frame is None:
        return None, None
    region = look.get("region") or hint
    width = bounded_int("max_width", look.get("max_width", 480), 96, 960)
    return region, live.jpeg(live.crop(frame.image, region), width)


def validate_live_actions(actions):
    for action in actions:
        if ("key" in action) == ("click" in action):
            raise ValueError("Each action must contain exactly one key chord or click")
        if "key" in action:
            if not 1 <= len(action["key"]) <= 80:
                raise ValueError("Invalid key chord")
            keys = agnostic.chord_parts(action["key"])
            if not 1 <= len(keys) <= 5:
                raise ValueError("Use 1–5 simultaneous keys")
            for key in keys:
                DESKTOP.keysym(key)
            bounded_int("hold_ms", action.get("hold_ms", 45), 0, 2000)


def validate_held(held):
    if not isinstance(held, list) or len(held) > 4:
        raise ValueError("held takes up to 4 keys")
    for key in held:
        if not isinstance(key, str) or len(agnostic.chord_parts(key)) != 1 or "+" in key:
            raise ValueError("each held entry is one key name")
        DESKTOP.keysym(key)


def job_request(feed, name, args):
    if name == "cancel_live_job":
        with feed.cv:
            if feed.job is None or feed.job["id"] != args["job"]:
                return {"status": "not_running"}
            feed.job["cancel"].set()
            feed.cv.notify_all()
            return {"status": "cancelling", "job": args["job"]}
    if name == "live_job_status":
        with feed.cv:
            job = feed.job
            if job is None:
                return {"status": "not_running", "watches_in_use": len(feed.watches)}
            return {"status": "paused" if job.get("paused") else "running", "job": job["id"], **job["progress"],
                    "paused_ms": job.get("paused_ms", 0),
                    **({"kind": "tracker", "track": job["track"], "reading": job.get("reading")} if job.get("track") else {}),
                    "elapsed_ms": live.now() - job["started_ms"],
                    "remaining_ms": max(0, job["deadline"] - live.now()),
                    "actions": job["actions"], "held": job["held"], "interval_ms": job["interval_ms"]}
    if name == "update_live_job":
        if "actions" in args:
            validate_live_actions(args["actions"])
        if "held" in args:
            validate_held(args["held"])
        if "interval_ms" in args:
            bounded_int("interval_ms", args["interval_ms"], 30, 2000)
        with feed.cv:
            job = feed.job
            if job is None or job["id"] != args["job"]:
                return {"status": "not_running"}
            if job.get("track"):
                if "track" in args:
                    job["track"] = track_spec({**job["track"], **args["track"]}, feed.frame)
                if "held" in args:
                    job["held"] = args["held"]
                job["revision"] += 1
                feed.cv.notify_all()
                return {"status": "updated", "job": job["id"], "revision": job["revision"],
                        "track": job["track"], "held": job["held"], "reading": job.get("reading")}
            if not job["reflex"]:
                raise ValueError("Only a reflex or a tracker can be updated; a checked chain runs its fixed steps")
            for key in ("actions", "held", "interval_ms"):
                if key in args:
                    job[key] = args[key]
            job["revision"] += 1
            feed.cv.notify_all()
            return {"status": "updated", "job": job["id"], "revision": job["revision"],
                    "actions": job["actions"], "held": job["held"], "interval_ms": job["interval_ms"]}
    feed_rules(args)
    duration = bounded_int("max_duration_ms", args["max_duration_ms"], 100, 600000)
    deadline_ms = args.get("deadline_ms")
    validate_deadline(deadline_ms)
    if deadline_left(deadline_ms) <= 0:
        return {"status": "deadline", "reason": "absolute deadline already expired",
                "actions_dispatched": 0}
    if deadline_ms is not None:
        duration = min(duration, max(0, int(deadline_left(deadline_ms) * 1000)))
    if name == "start_tracker":
        return start_tracker(feed, args, duration)
    reflex = name == "start_reflex"
    if reflex:
        actions = args["actions"]
        if not 1 <= len(actions) <= 4:
            raise ValueError("Provide 1–4 reflex actions")
        bounded_int("max_repeats", args["max_repeats"], 1, 100000)
        validate_held(args.get("held", []))
        if "pause_while" in args:
            pause = args["pause_while"]
            if pause["kind"] != "visual_change" or pause.get("compare") != "baseline" or not pause.get("region"):
                raise ValueError("pause_while must be a visual_change rule with compare:'baseline' and a region")
            live.Watch([pause])
        bounded_int("interval_ms", args.get("interval_ms", 120), 30, 2000)
        stop_rules = [args["stop"], *args.get("stop_any", [])]
        live.Watch(stop_rules)
    else:
        if not 1 <= len(args["steps"]) <= 12:
            raise ValueError("Provide 1–12 checked steps")
        actions = [s["action"] for s in args["steps"]]
        for step in args["steps"]:
            live.Watch([step["expect"]])
            if step["expect"]["kind"] == "timeout":
                raise ValueError("A timeout is not verification of an action result")
            bounded_int("timeout_ms", step["timeout_ms"], 100, 8000)
    validate_live_actions(actions)
    with feed.cv:
        prune_job_watches(feed)
        if feed.job:
            raise ValueError("A live job is already running on this feed; steer it with update_live_job or cancel it")
        if not feed.frame or feed.stop.is_set():
            raise ValueError("Live feed is not ready; check latest_frame")
        if len(feed.watches) >= 5:
            raise ValueError("No free watch slot: unwatch the watches you registered yourself")
        done_id = secrets.token_urlsafe(18)
        done = live.Watch([{"name": "completion", "kind": "visual_change"}])
        done.rules = []
        feed.watches[done_id] = done
        job = {"id": secrets.token_urlsafe(18), "cancel": threading.Event(), "reflex": reflex,
               "actions": args.get("actions"), "held": list(args.get("held", [])),
               "interval_ms": args.get("interval_ms", 120), "revision": 0,
               "started_ms": live.now(), "deadline": live.now() + duration,
               "progress": {"iterations": 0, "actions_dispatched": 0}}
        feed.job = job
        if reflex:
            try:
                job["condition"] = register_feed_watch(feed, stop_rules)
                if "pause_while" in args:
                    job["pause"] = register_feed_watch(feed, [args["pause_while"]])
            except Exception:
                if job.get("condition"):
                    job["condition"][1].closed = True
                    feed.watches.pop(job["condition"][0], None)
                del feed.watches[done_id]
                feed.job = None
                raise
    threading.Thread(target=run_live_job, args=(feed, job, done, args, reflex, live.now() + duration),
                     daemon=True).start()
    return {"status": "running", "job": job["id"], "watch": done_id, "feed": feed.id,
            "completion_retention_ms": 30000}


def prune_job_watches(feed):
    """Caller holds feed.cv. A finished job's completion watch frees itself once read, or after 30 s."""
    for ident, old in list(feed.watches.items()):
        finished = getattr(old, "job_finished_ms", None)
        if finished is not None and not old.waiting and (
                getattr(old, "job_delivered", False) or live.now() - finished > 30000):
            old.closed = True
            del feed.watches[ident]


def start_tracker(feed, args, duration):
    validate_held(args.get("held", []))
    stop_rules = [args["stop"], *args.get("stop_any", [])] if "stop" in args else []
    if "stop_any" in args and "stop" not in args:
        raise ValueError("stop_any needs a stop rule")
    if stop_rules:
        live.Watch(stop_rules)
    with feed.cv:
        prune_job_watches(feed)
        if feed.job:
            raise ValueError("A live job is already running on this feed; steer it with update_live_job or cancel it")
        if not feed.frame or feed.stop.is_set():
            raise ValueError("Live feed is not ready; check latest_frame")
        if len(feed.watches) >= 5:
            raise ValueError("No free watch slot: unwatch the watches you registered yourself")
        spec = track_spec(args["track"], feed.frame)
        for key in (spec["left_key"], spec["right_key"], *spec.get("ease_keys", []),
                    *(spec.get("stuck") or {}).get("keys", [])):
            DESKTOP.keysym(key)
        done_id = secrets.token_urlsafe(18)
        done = live.Watch([{"name": "completion", "kind": "visual_change"}])
        done.rules = []
        feed.watches[done_id] = done
        job = {"id": secrets.token_urlsafe(18), "cancel": threading.Event(), "reflex": False, "track": spec,
               "held": list(args.get("held", [])), "revision": 0, "actions": None, "interval_ms": spec.get("period_ms", 60),
               "started_ms": live.now(), "deadline": live.now() + duration, "reading": None,
               "progress": {"iterations": 0, "actions_dispatched": 0}}
        feed.job = job
        if stop_rules:
            try:
                job["condition"] = register_feed_watch(feed, stop_rules)
            except Exception:
                del feed.watches[done_id]
                feed.job = None
                raise
    threading.Thread(target=run_tracker_job, args=(feed, job, done, args), daemon=True).start()
    return {"status": "running", "job": job["id"], "watch": done_id, "feed": feed.id, "kind": "tracker",
            "completion_retention_ms": 30000}


def run_tracker_job(feed, job, done, args):
    """Per fresh frame: measure, decide, tap. Held keys stay down; everything is released on any exit."""
    desk = Desktop()
    desk.window_id = feed.window
    desk.yield_to_user = args.get("yield_to_user", True)
    cancel = job["cancel"]
    down = {}
    stats = {"job": job["id"], "iterations": 0, "actions_dispatched": 0, "lost_frames": 0,
             "left_ms": 0, "right_ms": 0, "eased_ms": 0, "blind_cycles": 0, "recoveries": 0}
    signature, still_since = None, None
    reason = "max_duration"
    condition = job.get("condition")

    def key(name, pressed):
        if pressed == (name in down):
            return
        if pressed:
            sym = dbus.UInt32(desk.keysym(name))
            desk.session.NotifyKeyboardKeysym(sym, True)
            down[name] = sym
        else:
            desk.session.NotifyKeyboardKeysym(down.pop(name), False)

    try:
        with DESKTOP_LOCK:
            desk.ensure(feedback=False)
        last_seq, focus_at = 0, 0
        while True:
            desk.check_input()
            if cancel.is_set():
                reason = "cancelled"
                break
            if feed.stop.is_set():
                reason = feed.status
                break
            now = live.now()
            if now >= job["deadline"] or deadline_left(args.get("deadline_ms")) <= 0:
                reason = "deadline" if args.get("deadline_ms") is not None and deadline_left(args["deadline_ms"]) <= 0 else "max_duration"
                break
            if now - focus_at > 250:
                try:
                    state = desk.target()
                except RuntimeError:
                    reason = "focus_lost"
                    break
                if state["focused_id"] != feed.window:
                    reason = "focus_changed"
                    break
                focus_at = now
            with feed.cv:
                if condition and condition[1].events:
                    stats["matched"] = condition[1].events.popleft()[0]
                    reason = "condition_matched"
                    break
                if not feed.frame or feed.frame.seq == last_seq:
                    feed.cv.wait(.03)
                frame, spec, held = feed.frame, job["track"], list(job["held"])
            if frame is None or live.now() - frame.arrival_ms > 400:
                for name in list(down):
                    key(name, False)
                stats["lost_frames"] += 1
                time.sleep(.02)
                continue
            last_seq = frame.seq
            period = spec.get("period_ms", 60)
            started = live.now()
            try:
                reading, _ = tracker.measure(frame.image, spec)
            except ValueError:
                reason = "region_invalid"       # the window was resized: never guess a new band
                break
            signature, same = tracker.frozen(signature, frame.image, spec)
            still_since = (still_since or started) if same else None
            stuck = spec.get("stuck")
            if stuck and still_since and started - still_since >= stuck.get("still_ms", 1500):
                for name in list(down):
                    key(name, False)
                for name in stuck["keys"]:
                    key(name, True)
                until = live.now() + stuck.get("hold_ms", 1200)
                while live.now() < until and not cancel.is_set() and not feed.stop.is_set():
                    time.sleep(.03)
                for name in stuck["keys"]:
                    key(name, False)
                stats["recoveries"] += 1
                signature, still_since, focus_at = None, None, 0
                continue
            side, duty, ease = tracker.decide(reading, spec)
            if reading["position"] is None:
                stats["blind_cycles"] += 1
            eased = set(spec.get("ease_keys", [])) if ease else set()
            for name in held:
                key(name, name not in eased)
            for name in [n for n in down if n not in held and n not in (spec["left_key"], spec["right_key"])]:
                key(name, False)
            forced = set(held) - eased            # a steering key the model put in held is never released here
            for name in (spec["left_key"], spec["right_key"]):
                if name != side and name not in forced:
                    key(name, False)
            press_ms = int(duty * period)
            if side and press_ms >= 8:
                key(side, True)
                stats["actions_dispatched"] += 1
                stats["right_ms" if side == spec["right_key"] else "left_ms"] += press_ms
                if duty < 1.0 and side not in forced:
                    time.sleep(press_ms / 1000)
                    key(side, False)
            elif side and side not in forced:
                key(side, False)
            if eased:
                stats["eased_ms"] += period
            stats["iterations"] += 1
            with feed.cv:
                job["reading"] = {**reading, "key": side, "duty": round(duty, 2), "eased": bool(eased),
                                  "frame_age_ms": started - frame.arrival_ms}
                job["progress"] = {"iterations": stats["iterations"], "actions_dispatched": stats["actions_dispatched"]}
            rest = period - (live.now() - started)
            if rest > 0:
                time.sleep(rest / 1000)
    except agnostic.StopInput as exc:
        reason = str(exc)
    except Exception as exc:
        reason = "input_or_observation_error"
        stats["error"] = str(exc)
    finally:
        with DESKTOP_LOCK:
            for sym in down.values():
                try:
                    desk.session.NotifyKeyboardKeysym(sym, False)
                except Exception:
                    pass
            down.clear()
            if desk.session is not None:
                desk.stop()
        with feed.cv:
            if condition:
                condition[1].closed = True
                feed.watches.pop(condition[0], None)
            stats["reason"] = reason
            stats["reading"] = job.get("reading")
            frame = feed.frame
            done.events.append(({"rule": "completion", "kind": "reflex", "change": stats,
                                 "detected_ms": live.now(), "frame_seq": frame.seq if frame else None}, None))
            done.job_finished_ms = live.now()
            feed.job = None
            feed.cv.notify_all()


def run_live_job(feed, job, done, args, reflex, deadline):
    desk = Desktop()
    desk.window_id = feed.window
    desk.yield_to_user = args.get("yield_to_user", True)
    cancel = job["cancel"]
    change = {"job": job["id"], "iterations": 0, "actions_dispatched": 0, "steps_completed": 0}
    active = job.get("condition")
    reason = "completed"
    held_down = {}

    def sync_held(want):
        """Press or release so exactly the wanted keys are down. Caller is inside the job thread."""
        want = list(want)
        if not want and not held_down:
            return
        with DESKTOP_LOCK:
            desk.ensure(feedback=False)
            for key in [k for k in held_down if k not in want]:
                try:
                    desk.session.NotifyKeyboardKeysym(held_down.pop(key), False)
                except dbus.DBusException:
                    pass
            for key in want:
                if key in held_down:
                    continue
                try:
                    state = desk.target()
                except RuntimeError as exc:
                    raise JobStop("focus_lost") from exc
                if state["focused_id"] != feed.window:
                    raise JobStop("focus_changed")
                sym = dbus.UInt32(desk.keysym(key))
                desk.session.NotifyKeyboardKeysym(sym, True)
                held_down[key] = sym

    def checkpoint():
        desk.check_input()
        desk.check_target(require_focus=True)
        if cancel.is_set() or feed.stop.is_set():
            raise JobStop("cancelled" if cancel.is_set() else feed.status)
        if deadline_left(args.get("deadline_ms")) <= 0:
            raise JobStop("deadline")
        if live.now() >= deadline:
            raise JobStop("deadline" if args.get("deadline_ms") is not None and
                          deadline_left(args["deadline_ms"]) <= .002 else "max_duration")

    def read_event(watch, eat=False):
        if not watch or not watch.events:
            return None
        event, _ = watch.events.popleft() if eat else watch.events[0]
        if event["change"].get("error"):
            raise JobStop("condition_error")
        return event

    def dispatch(action, stop_watch=None):
        checkpoint()
        with DESKTOP_LOCK:
            checkpoint()
            def focused():
                try:
                    return desk.target()
                except RuntimeError as exc:
                    raise JobStop("focus_lost") from exc
            state = focused()
            expected = action.get("focus_id", feed.window)
            if state["focused_id"] != expected:
                raise JobStop("focus_changed")
            with feed.cv:
                if read_event(stop_watch):
                    return False
                frame = feed.frame
                if not frame or live.now() - frame.arrival_ms > 500:
                    raise JobStop("stale_feed")
            if "click" in action:
                coords = action["click"]
                dispatched_at = live.now()
                def click_check(state):
                    checkpoint()
                    if state["focused_id"] != expected:
                        raise StaleLiveFrame("Focus changed before click")
                    with feed.cv:
                        if read_event(stop_watch):
                            raise StaleLiveFrame("Stop condition already matched")
                desk.input_guard = click_check
                try:
                    receipt = desk.app_click(coords["x"], coords["y"], coords["capture"],
                                             deadline_ms=int(time.time()*1000 + max(0, deadline-live.now())))
                finally:
                    desk.input_guard = None
                    CURSOR.restore()
                if not receipt["clicks_sent"]:
                    raise JobStop(receipt["stop_reason"])
                change["actions_dispatched"] += 1
                return dispatched_at
            pressed = []
            try:
                desk.ensure(feedback=False)
                checkpoint()
                if focused()["focused_id"] != expected:
                    raise JobStop("focus_changed")
                with feed.cv:
                    if read_event(stop_watch):
                        return False
                dispatched_at = live.now()
                for key in agnostic.chord_parts(action["key"]):
                    sym = dbus.UInt32(desk.keysym(key))
                    desk.session.NotifyKeyboardKeysym(sym, True)
                    pressed.append(sym)
                change["actions_dispatched"] += 1
                until = live.now() + action.get("hold_ms", 45)
                while live.now() < until:
                    with feed.cv:
                        if read_event(stop_watch):
                            break
                        feed.cv.wait(min(.015, max(0, until - live.now()) / 1000))
                    checkpoint()
                    if focused()["focused_id"] != expected:
                        raise JobStop("focus_changed")
                return dispatched_at
            finally:
                for sym in reversed(pressed):
                    try:
                        desk.session.NotifyKeyboardKeysym(sym, False)
                    except dbus.DBusException:
                        pass

    def wait(watch, until):
        with feed.cv:
            while True:
                checkpoint()
                event = read_event(watch, eat=True)
                if event:
                    return event
                left = until - live.now()
                if left <= 0:
                    return None
                feed.cv.wait(min(50, left, max(0, deadline - live.now())) / 1000)

    def remove(registration):
        if registration:
            with feed.cv:
                ident, watch = registration
                watch.closed = True
                feed.watches.pop(ident, None)

    try:
        if reflex:
            watch = active[1]
            if any(rule["kind"] == "text" for rule in watch.rules):
                with feed.cv:
                    while not watch.baseline_ready:
                        checkpoint()
                        feed.cv.wait(.03)
            reason = "max_repeats"
            pause = job.get("pause")
            pause_name = args["pause_while"]["name"] if pause else None

            def paused_now():
                # Level, not edge: the rule's memo says whether the region differs from the baseline right now.
                return bool(pause and pause[1].state.get(pause_name, {}).get("active"))

            for _ in range(args["max_repeats"]):
                checkpoint()
                if paused_now():
                    sync_held([])
                    since = live.now()
                    with feed.cv:
                        job["paused"] = True
                    while paused_now():
                        checkpoint()
                        with feed.cv:
                            pause[1].events.clear()
                            if read_event(watch):
                                break
                            feed.cv.wait(.05)
                    with feed.cv:
                        job["paused"] = False
                        job["paused_ms"] = job.get("paused_ms", 0) + live.now() - since
                    change["paused_ms"] = job["paused_ms"]
                with feed.cv:
                    actions = list(job.get("actions") or args["actions"])
                    held = list(job.get("held", args.get("held", [])))
                    interval = job.get("interval_ms", args.get("interval_ms", 120))
                sync_held(held)
                for action in actions:
                    if not dispatch(action, watch):
                        break
                else:
                    change["iterations"] += 1
                with feed.cv:
                    job["progress"] = {"iterations": change["iterations"],
                                       "actions_dispatched": change["actions_dispatched"]}
                event = wait(watch, live.now() + interval)
                if event:
                    change["matched"] = event
                    reason = "condition_matched"
                    break
        else:
            for index, step in enumerate(args["steps"], 1):
                checkpoint()
                change.update(step=index, expected=step["expect"])
                with feed.cv:
                    active = register_feed_watch(feed, [step["expect"]])
                try:
                    watch = active[1]
                    # OCR baseline is asynchronous. Never send a checked action
                    # until the baseline is ready, or a transition can be missed.
                    if step["expect"]["kind"] == "text":
                        with feed.cv:
                            while not watch.baseline_ready:
                                checkpoint()
                                feed.cv.wait(.03)
                            read_event(watch)
                    action_start = dispatch(step["action"])
                    until = action_start + step["timeout_ms"]
                    event = wait(watch, until)
                    while event and event.get("observed_ms", event["frame_arrival_ms"]) < action_start:
                        event = wait(watch, until)
                    if not event:
                        with feed.cv:
                            change["observed"] = feed.metadata(feed.frame)
                            change["visible_popups"] = list(feed.dialogs.values())
                            change["last_text"] = watch.state.get(step["expect"]["name"], {}).get("text")
                        reason = "expectation_timeout"
                        break
                    change["observed"] = event
                    change["steps_completed"] += 1
                finally:
                    remove(active)
                    active = None
    except (JobStop, agnostic.StopInput) as exc:
        reason = str(exc)
    except Exception as exc:
        reason = "input_or_observation_error"
        change["error"] = str(exc)
    finally:
        with DESKTOP_LOCK:
            for sym in held_down.values():
                try:
                    desk.session.NotifyKeyboardKeysym(sym, False)
                except Exception:
                    pass
            held_down.clear()
            if desk.session is not None:
                desk.stop()
        remove(active)
        remove(job.get("pause"))
        with feed.cv:
            change["reason"] = reason
            frame = feed.frame
            region = feed.metadata(frame).get("window_region_hint")
        evidence = None
        if frame is not None:
            evidence = live.crop(frame.image, region)
            change["archive"] = ARCHIVE.enqueue(
                "mismatch" if reason == "expectation_timeout" else "job", evidence, {
                    "feed": feed.id, "window_id": feed.window, "frame_seq": frame.seq,
                    "generation": frame.generation, "arrival_ms": frame.arrival_ms,
                    "job_id": job["id"], "job_kind": "reflex" if reflex else "checked_chain",
                    "reason": reason, "step": change.get("step"), "region": region,
                })
            evidence = evidence.copy()
            evidence.thumbnail((960, 960))
        with feed.cv:
            done.events.append(({"rule": "completion", "kind": "reflex" if reflex else "checked_chain",
                                 "change": change, "detected_ms": live.now(),
                                 "frame_seq": frame.seq if frame else None}, evidence))
            done.job_finished_ms = live.now()
            feed.job = None
            feed.cv.notify_all()


def live_request(name, args, scope):
    if name == "timer":
        return live_content(benchmark_timer(scope, **args))
    if name == "pads":
        try:
            return live_content(pads.call(**args))
        except (ValueError, RuntimeError, OSError) as exc:
            return live_content({"error": str(exc)})
    if name == "frame_archive_stats":
        return live_content(ARCHIVE.stats())
    if name == "open_feed":
        idle = bounded_int("idle_ms", args.get("idle_ms", 120000), 3000, 300000)
        feed = LIVE.open(scope, ATTACHMENTS.get(scope), idle)
        return live_content(feed.metadata())
    feed = LIVE.get(scope, args["feed"])
    if name == "close_feed":
        LIVE.close(scope)
        return live_content(feed.metadata())
    if name == "burst_sheet":
        result, image = feed_view(feed, {k: v for k, v in args.items() if k not in ("feed","return_image")})
        if image:
            result["archive"] = ARCHIVE.enqueue("wake", image[2], {
                "window_id": feed.window, "region": result.get("region"), "kind": "explicit_burst",
                "source_frames": result.get("tiles"), "generation": result.get("generation")})
        return live_content(result, image if args.get("return_image",True) else None)
    if name == "live_clip":
        return live_content(feed_clip(feed, {k: v for k, v in args.items() if k != "feed"}))
    if name == "track_probe":
        with feed.cv:
            frame = feed.frame
        if frame is None:
            raise ValueError("Live feed is not ready; check latest_frame")
        spec = track_spec({"left_key": "Left", "right_key": "Right", **args["track"]}, frame)
        reading, hit = tracker.measure(frame.image, spec)
        side, duty, ease = tracker.decide(reading, spec)
        result = {**reading, "would_press": side, "duty": round(duty, 2), "would_ease": ease,
                  "region": spec["region"], "sample": spec["sample"], "frame_seq": frame.seq}
        image = live.jpeg(tracker.picture(frame.image, spec, hit)) if args.get("return_image", True) else None
        return live_content(result, image)
    if name in {"start_reflex", "start_checked_chain", "cancel_live_job", "update_live_job", "live_job_status",
                "start_tracker"}:
        look = args.pop("look", None) if isinstance(args, dict) else None
        clip = args.pop("clip", None) if isinstance(args, dict) else None
        result = job_request(feed, name, args)
        if clip is not None:
            result["clip"] = clip_summary(feed, clip)
        if look is not None and args.get("return_image",True):
            result["look_region"], image = look_image(feed, look)
            return live_content(result, image)
        return live_content(result)
    if name == "latest_frame":
        max_age = bounded_int("max_age_ms", args.get("max_age_ms", 250), 20, 5000)
        with feed.cv:
            frame = feed.frame
            result = feed.metadata(frame)
        if frame is None or result["age_ms"] > max_age:
            if frame is not None:
                result["status"] = "stale"
            return live_content(result)
        region = args.get("region", result["window_region_hint"])
        if "view" in args and args.get("return_image", True):
            result, image = feed_view(feed, {"region": region, "mode": "auto", **args["view"]}, frame)
            result["age_ms"] = live.now() - frame.arrival_ms
            with feed.cv:
                if feed.stop.is_set() or frame.generation != feed.generation or result["age_ms"] > max_age:
                    return live_content({**result, "status": "stale"})
                feed.remember_decision(frame, args["view"].get("region") or region)
            return live_content(result, image)
        width = bounded_int("max_width", args.get("max_width", 960), 96, 960)
        image = live.jpeg(live.crop(frame.image, region), width) if args.get("return_image", True) else None
        result["region"] = region or [0, 0, frame.image.width, frame.image.height]
        result["age_ms"] = live.now() - frame.arrival_ms
        with feed.cv:
            if feed.stop.is_set() or frame.generation != feed.generation or result["age_ms"] > max_age:
                return live_content({**result, "status": "stale"})
            if image:
                feed.remember_decision(frame, region)
        return live_content(result, image)
    with feed.cv:
        if name == "watch":
            if len(feed.watches) >= 4:
                raise ValueError("Watch limit reached")
            feed_rules(args)
            ident, made = register_feed_watch(feed, args["rules"])
            wait_ms = 900 if any(r["kind"] == "text" for r in args["rules"]) else 0
            return live_content({"feed": feed.id, "watch": ident, "status": "registered",
                                 **watch_report(feed, made, wait_ms)})
        watch = feed.watches.pop(args["watch"], None)
        if watch is None:
            raise ValueError("Unknown live watch")
        watch.closed = True
        feed.cv.notify_all()
        return live_content({"status": "closed"})


def start_wait_for(msg_id, args, scope):
    """Arm rules, then press keys, then wait: one call, and the watch removes itself."""
    feed = LIVE.get(scope, args["feed"])
    rules = [feed_rule(r) for r in args["rules"]]
    keys = args.get("keys")
    if keys is not None:
        for chord in keys:
            for part in agnostic.chord_parts(chord):
                DESKTOP.keysym(part)
    with feed.cv:
        prune_job_watches(feed)
        ident, watch = register_feed_watch(feed, rules)
        if any(r["kind"] == "text" for r in rules):
            until = live.now() + 900
            while not watch.baseline_ready and live.now() < until and not feed.stop.is_set():
                feed.cv.wait(.03)
    sent = None
    if keys:
        try:
            with DESKTOP_LOCK:
                desk = Desktop()
                desk.window_id = feed.window
                desk.yield_to_user = args.get("yield_to_user", True)
                try:
                    desk.input_guard = lambda state: None  # never activate a window in wait_for
                    desk.target()
                    sent = desk.press_keys(keys, args.get("hold_ms", 60), args.get("gap_ms", 90))
                finally:
                    desk.stop()
                    CURSOR.restore()
        except Exception:
            with feed.cv:
                watch.closed = True
                feed.watches.pop(ident, None)
            raise
    look = args.get("look") or {}
    view = {"mode": "latest", **({"region": look["region"]} if look.get("region") else {})}
    wait_args = {"feed": args["feed"], "watch": ident, "timeout_ms": args.get("timeout_ms", 20000),
                 "return_image": args.get("return_image", True), "view": view,
                 "_auto_unwatch": True, "_extra": {"keys_sent": sent and sent.get("keys_sent")},
                 "_max_width": look.get("max_width", 480)}
    if "clip" in args:
        wait_args["clip"] = args["clip"]
    start_live_wait(msg_id, wait_args, scope)


def start_live_wait(msg_id, args, scope):
    feed = LIVE.get(scope, args["feed"])
    timeout = bounded_int("timeout_ms", args.get("timeout_ms", 20000), 1, 25000)
    wait_until = live.now() + timeout
    cancelled = threading.Event()
    with feed.cv:
        watch = feed.watches.get(args["watch"])
        if watch is None or watch.waiting:
            raise ValueError("Unknown watch or it already has an active wait")
        watch.waiting = True
    with WAIT_LOCK:
        WAITERS[msg_id] = (scope, feed, cancelled)

    def run():
        events = []
        evidence = None
        released = False

        def release_wait():
            nonlocal released
            if not released:
                with WAIT_LOCK:
                    WAITERS.pop(msg_id, None)
                with feed.cv:
                    watch.waiting = False
                released = True

        try:
            with feed.cv:
                while True:
                    if cancelled.is_set():
                        status = "cancelled"
                        break
                    if feed.stop.is_set() or watch.closed:
                        status = feed.status if feed.stop.is_set() else "closed"
                        break
                    while watch.events and live.now() - watch.events[0][0]["detected_ms"] > 30000:
                        watch.events.popleft()
                        watch.dropped += 1
                    if watch.events:
                        for event, image in watch.events:
                            events.append(event)
                            evidence = image or evidence
                        watch.events.clear()
                        status = "event"
                        if getattr(watch, "job_finished_ms", None) is not None:
                            # The completion result is being delivered: free its slot now.
                            watch.job_delivered = True
                            watch.closed = True
                            feed.watches.pop(args["watch"], None)
                        break
                    remaining = wait_until - live.now()
                    if remaining <= 0:
                        status = "timeout"
                        break
                    feed.cv.wait(remaining / 1000)
                if args.get("_auto_unwatch"):
                    watch.closed = True
                    feed.watches.pop(args["watch"], None)
                result = {**args.get("_extra", {}), "status": status, "event": events[0] if events else None, "events": events,
                          "dropped_events": watch.dropped,
                          "diagnostics": {"baseline_ready": watch.baseline_ready,
                                          "ocr_attempts": watch.ocr_attempts,
                                          "ocr_errors": watch.ocr_errors,
                                          "last_ocr_ms": watch.last_ocr_ms,
                                          "matched_events": watch.matched,
                                          **watch_report(feed, watch)},
                          "current": feed.metadata(feed.frame)}
                watch.dropped = 0
            if not cancelled.is_set():
                if events and args.get("return_image", True):
                    try:
                        options = {"mode": "auto", **args.get("view", {})}
                        if events[-1].get("region"):
                            options.setdefault("region", events[-1]["region"])
                        bounds = events[-1]["change"].get("changed_bounds")
                        if bounds and "region" not in args.get("view", {}):
                            left, top, right, bottom = bounds
                            hint = result["current"].get("window_region_hint")
                            if hint:
                                options["region"] = [max(0, left - 8), max(0, top - 8),
                                                     min(hint[2], right + 8), min(hint[3], bottom + 8)]
                        result["view"], image = feed_view(feed, options)
                        # Prefer latched evidence if the triggering state no longer
                        # resembles the latest view; emit one image per wake.
                        job_event = events[-1]["kind"] in {"reflex", "checked_chain"}
                        if image and (not evidence or (not job_event and result["view"].get("view") == "burst")
                                      or args.get("view", {}).get("mode") == "latest"):
                            evidence = image[2]
                            payload = image
                        else:
                            payload = None
                    except (ValueError, OSError) as exc:
                        result["view_error"] = str(exc)
                        payload = None
                else:
                    payload = None
                if evidence and status == "event" and not any(
                        e["kind"] in {"reflex", "checked_chain"} for e in events):
                    result["archive"] = ARCHIVE.enqueue("wake", evidence, {
                        "window_id": feed.window, "watch_id": args["watch"], "events": events,
                        "source_frames": result.get("view", {}).get("tiles"),
                        "region": (result.get("view", {}).get("region") if payload else
                                   events[-1].get("region"))})
                elif status in {"event", "timeout"} and not any(
                        e["kind"] in {"reflex", "checked_chain"} for e in events):
                    result["archive"] = promote_frame(feed, feed.frame, "wake", watch_id=args["watch"],
                                                       wake_status=status, events=events)
                if evidence is not None and args.get("return_image", True) and payload is None:
                    payload = live.jpeg(evidence)
                if args.get("_auto_unwatch") and args.get("return_image", True):
                    # wait_for always answers with the newest frame, small by default, event or timeout.
                    _, fresh = look_image(feed, {"region": args.get("view", {}).get("region"),
                                                 "max_width": args.get("_max_width", 480)})
                    payload = fresh or payload
                if "clip" in args:
                    try:
                        result["clip"] = clip_summary(feed, args["clip"])
                    except (ValueError, OSError, RuntimeError) as exc:
                        result["clip_error"] = str(exc)
                release_wait()
                if not cancelled.is_set():
                    reply(msg_id, live_content(result, payload))
        finally:
            release_wait()

    threading.Thread(target=run, daemon=True).start()

INLINE_TOOLS = {"input_sequence", "app_screenshot", "get_screenshot", "act_and_observe", "inspect_ui", "zoom_ui", "read_popup",
                "click_ui", "read_visible_text", "turn_state", *OBSERVABLE_ACTIONS}

def default_image(name):
    return os.environ.get("AETHERION_CU_LEGACY_IMAGES")=="1" or name in {
        "app_screenshot","get_screenshot","latest_frame","burst_sheet"}


for _name, _spec in TOOLS.items():
    _props = _spec["inputSchema"]["properties"]
    if "return_image" in _props or _name in {"burst_sheet","live_job_status","update_live_job"}:
        _props["return_image"] = {"type":"boolean","default":default_image(_name),
                                  "description":"Include the inline image with this reply."}


def tool_content(name, args, result):
    images = []
    if name in INLINE_TOOLS and args.get("return_image", default_image(name)):
        shot = result.get("screenshot") or result.get("before") or result
        path = result.get("proof", {}).get("strip") or result.get("marks_path") or shot.get("filepath")
        if (name == "act_and_observe" or args.get("observe")) and not result.get("proof"):
            path = None
        if path:
            try:
                with Image.open(path) as source:
                    image = source.convert("RGB")
                    image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
                    buffer = io.BytesIO()
                    image.save(buffer, format="PNG")
                    mime = "image/png"
                    if buffer.tell() > 900_000:
                        buffer = io.BytesIO()
                        image.save(buffer, format="JPEG", quality=88)
                        mime = "image/jpeg"
                    result["inline_image"] = {"width": image.width, "height": image.height,
                                              "source_width": source.width, "source_height": source.height,
                                              "path": path}
                images.append({"type": "image", "mimeType": mime,
                               "data": base64.b64encode(buffer.getvalue()).decode("ascii")})
            except OSError as exc:
                result["inline_image_error"] = str(exc)
    return [{"type": "text", "text": json.dumps(result)}, *images]


def handle(message):
    method = message.get("method")
    msg_id = message.get("id")
    if method == "initialize":
        reply(msg_id, {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "linux-computer-use", "version": "1.9.0"},
        })
        return
    if method in {"notifications/initialized", "initialized"}:
        return
    if method == "notifications/cancelled":
        params = message.get("params") or {}
        with WAIT_LOCK:
            waiting = WAITERS.get(params.get("requestId"))
        if waiting:
            CALL_SCOPES.pop(params.get("requestId"), None)
            _, feed, cancelled = waiting
            cancelled.set()
            with feed.cv:
                feed.cv.notify_all()
        return
    if method == "tools/list":
        reply(msg_id, {"tools": [
            {"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]}
            for name, spec in TOOLS.items()
        ]})
        return
    if method == "tools/call":
        params = message.get("params") or {}
        meta = params.get("_meta") or {}
        scope = meta.get("aetherion/sessionID") or meta.get("sessionID")
        name, args = params.get("name"), params.get("arguments") or {}
        if name in TOOLS and "return_image" in TOOLS[name]["inputSchema"]["properties"]:
            args = {"return_image":default_image(name), **args}
        CALL_SCOPES[msg_id] = scope
        if name in LIVE_TOOLS:
            try:
                if "space" in args:
                    args = dict(args)
                    space = args.pop("space")
                    if name not in FRACTION_TOOLS or space not in ("pixel","window_fraction"):
                        raise ValueError("unsupported coordinate space")
                    if space == "window_fraction":
                        feed = LIVE.get(scope,args["feed"])
                        with feed.cv:
                            if feed.window != ATTACHMENTS.get(scope) or not feed.frame:
                                raise ValueError("window_fraction requires a current attached frame")
                            args = agnostic.fractions(args,feed.frame.image.size)
                if name in INPUT_TOOLS and (name != "wait_for" or args.get("keys")):
                    preflight = Desktop()
                    preflight.window_id = ATTACHMENTS.get(scope)
                    preflight.yield_to_user = args.get("yield_to_user", True)
                    preflight.check_input()
                    preflight.check_target()
                if name == "await_event":
                    start_live_wait(msg_id, args, scope)
                elif name == "wait_for":
                    start_wait_for(msg_id, args, scope)
                else:
                    reply(msg_id, live_request(name, args, scope))
            except agnostic.StopInput as exc:
                reply(msg_id, {**live_content({"error":str(exc), "code":str(exc), "stop_reason":str(exc)}), "isError": True})
            except Exception as exc:
                reply(msg_id, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
            return
        with DESKTOP_LOCK:
            DESKTOP.window_id = ATTACHMENTS.get(scope)
            try:
                DESKTOP.yield_to_user = args.pop("yield_to_user", True)
                if name in INPUT_TOOLS:
                    DESKTOP.check_input()
                    if name not in ("restore_window","broadcast_keys"):
                        DESKTOP.check_target()
                result = call_tool(name, args, scope)
                if isinstance(result, dict) and result.get("stop_reason") in (
                        "user_active", "target_minimized", "target_covered"):
                    result["code"] = result["stop_reason"]
                    result["error"] = result["code"]
            except agnostic.StopInput as exc:
                result = {"error":str(exc), "code":str(exc), "stop_reason":str(exc)}
                if name == "input_sequence":
                    result.update(steps_done=0, timeline=[])
            except ExtensionNeeded as exc:
                result = {"code":"extension_needed", "error":str(exc)}
            except Exception as exc:
                text = str(exc) if isinstance(exc, ValueError) else f"{exc}\n{traceback.format_exc()}"
                reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})
                return
            finally:
                if DESKTOP.window_id:
                    ATTACHMENTS[scope] = DESKTOP.window_id
                else:
                    ATTACHMENTS.pop(scope, None)
                    OBSERVATION_DEFAULTS.pop(scope, None)
                    LIVE.close(scope, "detached")
                DESKTOP.window_id = None
                DESKTOP.stop()
                CURSOR.restore()
        if name in {"app_screenshot", "get_screenshot"} and result.get("filepath"):
            result["archive"] = ARCHIVE.enqueue("still_index", None, {
                "path": result["filepath"], "window_id": result.get("capture", {}).get("window_id"),
                "region": result.get("capture", {}).get("region"), "kind": name})
        reply(msg_id, {"content": tool_content(name, args, result),
                       **({"isError": True} if isinstance(result, dict) and "code" in result else {})})
        return
    if msg_id is not None:
        error(msg_id, f"unknown method: {method}")


def cli(argv):
    desk = DESKTOP
    cmd = argv[1]
    if cmd in ("find", "click_query"):
        if len(argv) not in (3, 7):
            raise SystemExit(f"usage: {cmd} QUERY [LEFT TOP RIGHT BOTTOM]")
        region = tuple(map(int, argv[3:])) if len(argv) == 7 else None
        found = locate(argv[2], region)
        if cmd == "click_query" and len(found["hits"]) == 1:
            hit = found["hits"][0]
            found["clicked"] = desk.click(hit["x"], hit["y"])
        print(json.dumps(found))
    elif cmd == "screenshot":
        if len(argv) not in (2, 6):
            raise SystemExit("usage: screenshot [LEFT TOP RIGHT BOTTOM]")
        region = tuple(map(int, argv[2:])) if len(argv) == 6 else None
        print(json.dumps(desk.screenshot(region)))
    elif cmd == "keys":
        print(json.dumps(desk.press_keys(argv[2:])))
    elif cmd == "keys_checked":
        if len(argv) != 3:
            raise SystemExit("usage: keys_checked '{\"keys\":[\"return\"], ...}'")
        print(json.dumps(call_tool("press_keys", json.loads(argv[2]))))
    elif cmd == "click":
        print(json.dumps(desk.click(float(argv[2]), float(argv[3]), argv[4] if len(argv) > 4 else "left", int(argv[5]) if len(argv) > 5 else 1)))
    elif cmd == "drag":
        if len(argv) not in (6, 7):
            raise SystemExit("usage: drag X0 Y0 X1 Y1 [button]   (desktop screenshot pixels)")
        print(json.dumps(desk.drag(*map(float, argv[2:6]), argv[6] if len(argv) > 6 else "left")))
    elif cmd == "key":
        print(json.dumps(desk.press_key(argv[2])))
    elif cmd == "type":
        print(json.dumps(desk.type_text(argv[2])))
    elif cmd == "scroll":
        print(json.dumps(desk.scroll(float(argv[2]), float(argv[3]))))
    else:
        raise SystemExit("usage: screenshot [LEFT TOP RIGHT BOTTOM] | click X Y [button] [count] | drag X0 Y0 X1 Y1 [button] | key CHORD | keys CHORD... | type TEXT | scroll DX DY")
    desk.stop()


def main():
    import atexit
    atexit.register(CURSOR.restore)
    if len(sys.argv) > 1:
        cli(sys.argv)
        return
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                error(None, str(exc))
                continue
            handle(message)
    finally:
        for scope in list(LIVE.by_scope):
            LIVE.close(scope, "disconnected")
        ARCHIVE.flush(.5)


if __name__ == "__main__":
    main()
