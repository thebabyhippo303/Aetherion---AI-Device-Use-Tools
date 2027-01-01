# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Window-independent parts of the Linux input contract."""
import time
import math
import re
from collections import deque
from threading import Lock
from PIL import Image, ImageChops

# An outside key's down/up pair can be only 11 ms apart. Mutter reports the
# latest reset only; leave room for the idle and target D-Bus round trips.
HOLD_POLL_S = .005

# Canonical shared key names, aliases, and chord example across desktop drivers.
SHARED_KEYS = {
    "aliases": {
        "Return": ["Enter"],
        "Super": ["Win", "Meta", "Windows"],
        "Control": ["Ctrl", "Ctl"],
        "Alt": ["Option"],
        "Shift": [],
        "Escape": ["Esc"],
        "Tab": [],
        "space": ["Spacebar"],
        "BackSpace": ["Backspace"],
        "Delete": ["Del"],
        "Insert": ["Ins"],
        "Home": [],
        "End": [],
        "Page_Up": ["PageUp", "Page Up", "PgUp", "Prior"],
        "Page_Down": ["PageDown", "Page Down", "PgDn", "Next"],
        "Left": ["ArrowLeft"],
        "Right": ["ArrowRight"],
        "Up": ["ArrowUp"],
        "Down": ["ArrowDown"],
    },
    "game_keys": [
        "Up", "Down", "Left", "Right",
        "x", "z", "c", "v", "a", "s", "t", "f", "g", "h",
        "Return", "Escape", "Tab", "space",
    ],
    "chord_example": "ctrl+z",
}


def chord_parts(key):
    # Keep the two published multi-word names intact in old whitespace chords.
    return re.sub(r"\bpage\s+(up|down)\b",r"Page_\1",key,flags=re.I).replace("+"," ").split()

class RepeatClock:
    def __init__(self, first, period):
        self.first, self.period, self.last = first, period, None

    def matches(self, stamp):
        if self.last is None:
            hit = abs(stamp - self.first) <= max(20, min(100, 2*self.period))
        else:
            gap = stamp - self.last
            if 0 <= gap <= min(6, self.period/4):
                return True  # XWayland's up/down pair is one tick; retain its leading edge
            hit = self.period/2 <= gap <= 2*self.period
        if hit:
            self.last = stamp
        return hit


class Activity:
    """Mutter reports seat idle time, but not the device that reset it."""
    def __init__(self, motion=None):
        self.lock = Lock()
        self.sent = deque(maxlen=512)
        self.person = None
        self.previous = None
        self.ours = False
        self.held = {}
        self.motion = motion
        self.position = None
        self.pointer_send = None
        self.suspect = None
        self.repeat_owner = None
        self.release_tail = None

    def mark(self, t, pointer=False):
        with self.lock:
            self.sent.append(t)
            if pointer:
                self.pointer_send = t

    def key(self, owner, sym, pressed, t, repeat=None, position=None):
        with self.lock:
            if pressed:
                if not self.held:
                    self.position = position
                    if self.motion:
                        self.motion.start()
                t = t() if callable(t) else t
                cadence = RepeatClock(t + repeat[0], repeat[1]) if repeat else None
                self.held[owner, sym] = cadence
                if cadence:
                    self.repeat_owner = cadence
            else:
                cadence = self.held.pop((owner, sym), None)
                if cadence is self.repeat_owner:
                    # A tap displaced the previously held key. Do not expect
                    # the compositor to restart its repeats on the tap's key-up.
                    self.repeat_owner = None
                if cadence and cadence.last is not None:
                    # A queued repeat can reach the seat after the release.
                    # Bound the allowance to this release; never refresh on a sample.
                    grace = min(120, 2*cadence.period + 10)
                    self.release_tail = max(cadence.last,t-grace), t+grace
                self._finish(t)
            self.sent.append(t)

    def forget(self, owner, t):
        with self.lock:
            if any(k[0] is owner and v is self.repeat_owner for k,v in self.held.items()):
                self.repeat_owner = None
            self.held = {k:v for k,v in self.held.items() if k[0] is not owner}
            self._finish(t)

    def _finish(self, t):
        if not self.held:
            if self.motion:
                if self.motion.moved():
                    self.person = t
                    self.ours = False
                self.motion.close()
            self.position = None
            self.suspect = None

    def holding(self):
        with self.lock:
            return bool(self.held)

    def explained(self, stamp):
        if self.repeat_owner and self.repeat_owner.matches(stamp):
            return True
        if any(-3 <= stamp - s <= 60 for s in reversed(self.sent)):
            return True
        if self.release_tail and self.release_tail[0] <= stamp <= self.release_tail[1]:
            return True
        clocks = [c for c in reversed(self.held.values()) if c]
        for c in clocks:
            if c is not self.repeat_owner and c.matches(stamp):
                return True
        if not clocks:
            return False
        # An isolated anomaly can be a delayed sample. Require two distinct
        # anomalies close together. For a late tick, restart phase so the next
        # regular tick isn't mistaken for independent confirmation.
        previous = self.suspect
        if previous is not None and stamp - previous <= 6:
            return True
        self.suspect = stamp
        clock = max(clocks, key=lambda c: c.last if c.last is not None else -1)
        if stamp > (clock.last if clock.last is not None else clock.first) + 2*clock.period:
            clock.last = stamp
        return previous is None or stamp - previous > max(100, min(300, 4*clock.period))

    def sample(self, t, idle, position=None):
        stamp = t - idle
        with self.lock:
            if self.previous is None or stamp > self.previous + 3:
                self.previous = stamp
                self.ours = self.explained(stamp)
                if not self.ours:
                    self.person = stamp
            if self.held:
                clock = self.repeat_owner
                if clock:
                    anchor = clock.first if clock.last is None else clock.last
                    if t-anchor > 2*clock.period + 6:
                        # Even the outside key's down AND up can look like
                        # normal ticks. Its subsequent silence cannot.
                        self.person = t
                        self.ours = False
                        self.repeat_owner = None
                physical = self.motion and self.motion.moved()
                changed = position is not None and self.position is not None and position != self.position
                if position is not None:
                    self.position = position
                if physical or (changed and (self.pointer_send is None or t-self.pointer_send > 60)):
                    self.person = t
                    self.ours = False
            active = self.person is not None and t-self.person < 5000
            return {"idle_ms": idle, "active": active, "last_input_was_ours": self.ours and not active}


def ignore_mask(size, regions):
    mask = Image.new("L", size, 255)
    for box in regions:
        if (len(box) != 4 or any(type(n) is not int for n in box)
                or not (0 <= box[0] < box[2] <= size[0] and 0 <= box[1] < box[3] <= size[1])):
            raise ValueError("ignore_regions must be capture-relative pixel rectangles")
        mask.paste(0, tuple(box))
    return mask


def proof_images(before, after, mask):
    if before.size != after.size:
        raise ValueError("Window resized between proof captures")
    r, g, b = ImageChops.difference(before.convert("RGB"), after.convert("RGB")).split()
    diff = ImageChops.multiply(mask, ImageChops.lighter(r, ImageChops.lighter(g, b)))
    count = sum(diff.histogram()[1:])
    strip = Image.new("RGB", (before.width * 2, before.height))
    strip.paste(before)
    strip.paste(after, (before.width, 0))
    return strip, {"changed": bool(count), "changed_bbox": diff.getbbox(),
                   "changed_fraction": count / max(1, mask.histogram()[255])}


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"expected integer in {low}..{high}")
    return value


def fractions(args, size, *, nudge=False):
    """Convert only coordinate inputs; returned capture metadata stays opaque."""
    def unit(v, signed=False):
        if type(v) not in (int,float) or not (-int(signed) <= v <= 1):
            raise ValueError("invalid window fraction")
        return v
    def box(values):
        l,t,r,b = [unit(v) for v in values]
        if l >= r or t >= b:
            raise ValueError("empty fractional region")
        w,h = size
        return [math.floor(l*w),math.floor(t*h),math.ceil(r*w),math.ceil(b*h)]
    def visit(node):
        if isinstance(node,list):
            return [visit(child) for child in node]
        if not isinstance(node,dict):
            return node
        result = dict(node)
        if "region_space" in node:
            raise ValueError("choose region_space or window_fraction")
        dims = size
        if "capture" in node and ("x" in node or "y" in node):
            l,t,r,b = node["capture"]["region"]
            dims = r-l,b-t
        for k,v in node.items():
            if v is None or k in ("capture","image_size"):
                continue
            if k in ("x","y"):
                n = dims[k=="y"]
                result[k] = min(n-1,math.floor(unit(v)*n))
            elif k in ("dx","dy") and nudge:
                result[k] = round(unit(v,True)*dims[k=="dy"])
            elif k in ("region","observe_region","sample"):
                result[k] = box(v)
            elif k == "ignore_regions":
                result[k] = [box(z) for z in v]
            else:
                result[k] = visit(v)
        return result
    return visit(args)


def sequence_plan(steps, keysym):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
        raise ValueError("provide 1..32 steps")

    def chord(keys, minimum):
        if not isinstance(keys, list) or not minimum <= len(keys) <= 4:
            raise ValueError("expected a chord of up to four keys")
        parts = []
        for k in keys:
            if not isinstance(k, str) or not chord_parts(k):
                raise ValueError("empty or invalid key")
            parts.extend(keysym(p) for p in chord_parts(k))
        chord = tuple(dict.fromkeys(parts))
        if len(chord) > 4:
            raise ValueError("at most four keys in a chord")
        return chord

    plan, length = [], 0
    for s in steps:
        held = chord(s["hold"], 0)
        duration = integer(s["duration_ms"], 1, 5000)
        pause = integer(s.get("after_ms", 0), 0, 2000)
        length += duration + pause
        if length > 30000:
            raise ValueError("sequence exceeds 30 seconds")
        spans = []
        if "tap" in s:
            t = s["tap"]
            tapped = chord(t["keys"], 1)
            if set(tapped) & set(held):
                raise ValueError("tapped key is already held")
            period = integer(t["every_ms"], 1, 30000)
            width = integer(t["hold_ms"], 1, period)
            for offset in range(0, duration, period):
                spans.extend([(held + tapped, min(width, duration-offset)),
                              (held, min(period-width, max(0, duration-offset-width)))])
        else:
            spans.append((held, duration))
        plan.append((held, spans, pause))
    return plan


class StopInput(Exception):
    pass


def app_key(w):
    return w.get("app_key") or w.get("app") or (f"pid:{w['pid']}" if w.get("pid") else w["id"])


class Follow:
    def __init__(self, window, windows):
        self.window = window
        self.known = {w["id"] for w in windows}
        self.gone = None

    def poll(self, windows, now):
        if any(w["id"] == self.window["id"] for w in windows):
            self.known.update(w["id"] for w in windows)
            return None
        if self.gone is None:
            self.gone = now
        if now - self.gone > 10:
            return False
        matches = [w for w in windows if w["id"] not in self.known and
                   (app_key(w) == app_key(self.window) or
                    self.window.get("pid") and w.get("pid") == self.window["pid"])]
        return matches[0] if len(matches) == 1 else None


def run_sequence(plan, send, check, clock=time.monotonic, sleep=time.sleep):
    down, timeline = [], []
    start = clock()
    done, reason = 0, "completed"

    def sync(wanted):
        for k in reversed(down.copy()):
            if k not in wanted:
                send(k, False)
                down.remove(k)
        for k in wanted:
            if k not in down:
                check()
                down.append(k)
                send(k, True)

    def wait(until):
        while True:
            check()
            left = until - clock()
            if left <= 0:
                break
            sleep(min(HOLD_POLL_S, left))

    try:
        for i, (held, spans, pause) in enumerate(plan):
            check()
            at = clock()
            timeline.append({"step": i, "t_ms": round((at-start)*1000)})
            elapsed = 0
            sync(held)
            for wanted, duration in spans:
                elapsed += duration
                until = at + elapsed/1000
                if duration and clock() >= until:
                    continue  # a slow compositor missed this tap; do not replay a backlog
                sync(wanted)
                if duration:
                    wait(until)
            following = plan[i+1][0] if i+1 < len(plan) else ()
            sync([k for k in held if k in following])
            if pause:
                wait(at + (elapsed + pause)/1000)
            done += 1
    except StopInput as exc:
        reason = str(exc)
    finally:
        failed = None
        for k in reversed(down):
            try:
                send(k, False)
            except Exception as exc:
                failed = exc
        if failed:
            raise failed
    return {"steps_done": done, "stop_reason": reason, "timeline": timeline}
