# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Passive pointer signals for key holds. No grabs, injection or device writes."""
import ctypes
import os
import struct
from pathlib import Path


class PhysicalMotion:
    event = struct.Struct("@llHHi")

    def __init__(self):
        self.fds = set()

    def start(self):
        for node in Path("/dev/input").glob("event*"):
            try:
                dev = node.stat().st_rdev
                props = Path(f"/run/udev/data/c{os.major(dev)}:{os.minor(dev)}").read_text().splitlines()
                if not any("E:ID_INPUT_" + name + "=1" in props for name in
                           ("MOUSE", "TOUCHPAD", "POINTINGSTICK", "TABLET", "TOUCHSCREEN")):
                    continue
                if "/devices/virtual/input/" in str((Path("/sys/class/input")/node.name).resolve()):
                    continue
                self.fds.add(os.open(node, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC))
            except OSError:
                continue

    def moved(self):
        moved = False
        for fd in self.fds.copy():
            try:
                # Only motion matters. Never retain codes, values, or history.
                data = os.read(fd, self.event.size * 256)
                if not data:
                    os.close(fd)
                    self.fds.remove(fd)
                for _, _, kind, axis, value in self.event.iter_unpack(data):
                    if (kind == 2 and axis in (0, 1) and value) or (kind == 3 and axis in (0,1,53,54)):
                        moved = True
            except BlockingIOError:
                pass
            except OSError:
                os.close(fd)
                self.fds.remove(fd)
        return moved

    def close(self):
        for fd in self.fds:
            os.close(fd)
        self.fds.clear()


class XPointer:
    """Old bridge fallback: query position on a private thread-local X connection."""
    def __init__(self):
        self.display = None
        if not os.environ.get("DISPLAY"):
            return
        try:
            lib = ctypes.CDLL("libX11.so.6")
        except OSError:
            return
        ptr, xid = ctypes.c_void_p, ctypes.c_ulong
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ptr
        lib.XDefaultRootWindow.argtypes = [ptr]
        lib.XDefaultRootWindow.restype = xid
        lib.XQueryPointer.argtypes = [ptr, xid, *([ctypes.POINTER(xid)]*2),
                                      *([ctypes.POINTER(ctypes.c_int)]*4), ctypes.POINTER(ctypes.c_uint)]
        lib.XCloseDisplay.argtypes = [ptr]
        self.lib = lib
        self.display = lib.XOpenDisplay(None)
        if self.display:
            self.root = lib.XDefaultRootWindow(self.display)

    def read(self):
        if self.display:
            outputs = [t() for t in (ctypes.c_ulong, ctypes.c_ulong, *([ctypes.c_int]*4), ctypes.c_uint)]
            if self.lib.XQueryPointer(self.display, self.root, *(ctypes.byref(v) for v in outputs)):
                return (outputs[2].value, outputs[3].value)

    def __del__(self):
        if self.display:
            self.lib.XCloseDisplay(self.display)
