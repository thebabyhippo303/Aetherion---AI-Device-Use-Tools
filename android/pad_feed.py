# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Live picture and fluid game pad for an Android device, over adb only (nothing is installed on the device).

Pad: `input gamepad keyevent` does not reach every game. A handheld's own controls are an evdev game pad (/dev/input/eventN) and the adb
shell user is in the `input` group, so events written to that node are the pad itself: buttons, both analog sticks, triggers and D-pad,
exactly what the game reads. One persistent `adb shell` running `sendevent` lines carries them. The node, its buttons and its axis ranges
are read from the device (getevent -lp), never assumed.

Feed: `screenrecord --output-format=h264` streamed through adb into ffmpeg, decoded on this machine; the newest frame is always in
memory (plus a history of a few seconds, up to about 7 frames a second, for bursts). screenrecord stops after 180 s by itself: the feed
restarts it."""
import collections, io, re, struct, subprocess, threading, time
import numpy as np
from PIL import Image, ImageChops, ImageStat

# Linux gamepad codes (input-event-codes.h) under Android's button names (a = BUTTON_A ...)
BUTTONS = {"a": 0x130, "b": 0x131, "c": 0x132, "x": 0x133, "y": 0x134, "z": 0x135, "l1": 0x136, "r1": 0x137, "l2": 0x138, "r2": 0x139,
           "select": 0x13a, "start": 0x13b, "mode": 0x13c, "l3": 0x13d, "r3": 0x13e,
           "up": 0x220, "down": 0x221, "left": 0x222, "right": 0x223}
ABS_NAMES = {"ABS_X": 0x00, "ABS_Y": 0x01, "ABS_Z": 0x02, "ABS_RX": 0x03, "ABS_RY": 0x04, "ABS_RZ": 0x05, "ABS_GAS": 0x09, "ABS_BRAKE": 0x0a,
             "ABS_HAT0X": 0x10, "ABS_HAT0Y": 0x11}
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3


def event(t, c, v):
    return struct.pack("<qqHHi", 0, 0, t, c, v)   # 64-bit input_event; the kernel stamps the time


class Pad:
    """The device's own game pad, driven by writing its evdev node. Thread-safe; keeps held buttons and stick positions."""

    def __init__(self, adb_cmd):
        self.adb_cmd = adb_cmd            # list: [adb, -s, serial]
        self.lock = threading.RLock()
        self.proc = None
        self.node = None
        self.name = None
        self.keys = set()
        self.axes = {}                    # code -> (min, max)
        self.held = set()
        self.dirs = set()                 # held D-pad directions when the pad reports its D-pad on the hat axes
        self.sticks = {"lx": 0.0, "ly": 0.0, "rx": 0.0, "ry": 0.0, "lt": 0.0, "rt": 0.0}
        self.sent = 0

    def discover(self):
        out = subprocess.run(self.adb_cmd + ["shell", "getevent -lp"], capture_output=True, text=True, timeout=20).stdout.replace("\r", "")
        best = None
        for block in re.split(r"(?=^add device \d+: )", out, flags=re.M):
            m = re.match(r"add device \d+: (\S+)\s+name:\s+\"([^\"]*)\"", block)
            if not m or "BTN_GAMEPAD" not in block and "BTN_SOUTH" not in block:
                continue
            axes = {}
            for name, lo, hi in re.findall(r"(ABS_[A-Z0-9]+)\s*:\s*value -?\d+, min (-?\d+), max (-?\d+)", block):
                if name in ABS_NAMES:
                    axes[ABS_NAMES[name]] = (int(lo), int(hi))
            keys = {c for n, c in BUTTONS.items() if f"BTN_{n.upper()}" in block}
            names = re.findall(r"\b(BTN_[A-Z0-9_]+|KEY_[A-Z0-9_]+)\b", block)
            codes = {"BTN_GAMEPAD": 0x130, "BTN_SOUTH": 0x130, "BTN_A": 0x130, "BTN_EAST": 0x131, "BTN_B": 0x131, "BTN_C": 0x132, "BTN_NORTH": 0x133,
                     "BTN_X": 0x133, "BTN_WEST": 0x134, "BTN_Y": 0x134, "BTN_Z": 0x135, "BTN_TL": 0x136, "BTN_TR": 0x137, "BTN_TL2": 0x138, "BTN_TR2": 0x139,
                     "BTN_SELECT": 0x13a, "BTN_START": 0x13b, "BTN_MODE": 0x13c, "BTN_THUMBL": 0x13d, "BTN_THUMBR": 0x13e,
                     "BTN_DPAD_UP": 0x220, "BTN_DPAD_DOWN": 0x221, "BTN_DPAD_LEFT": 0x222, "BTN_DPAD_RIGHT": 0x223}
            keys |= {codes[n] for n in names if n in codes}
            score = len(axes) * 10 + len(keys) - (100 if "virtual" in m.group(2).lower() else 0)
            if best is None or score > best[0]:
                best = (score, m.group(1), m.group(2), keys, axes)
        if not best:
            raise ValueError("this device has no game pad input node (a phone without a pad: use taps on its touch buttons)")
        _, self.node, self.name, self.keys, self.axes = best
        ok = subprocess.run(self.adb_cmd + ["shell", f"test -w {self.node} && echo W"], capture_output=True, text=True, timeout=10).stdout
        if "W" not in ok:
            raise ValueError(f"{self.node} ({self.name}) is not writable from the adb shell on this device")
        return {"node": self.node, "name": self.name, "buttons": sorted(n for n, c in BUTTONS.items() if c in self.keys),
                "axes": sorted(n for n, c in ABS_NAMES.items() if c in self.axes)}

    def _pipe(self):
        if self.proc is None or self.proc.poll() is not None:
            if not self.node:
                self.discover()
            # A raw `cat > node` pipe breaks after a few presses (adb splits the stream, evdev rejects a write that is not a whole record
            # and cat exits). One persistent device shell running `sendevent` lines instead: whole records, still milliseconds.
            self.proc = subprocess.Popen(self.adb_cmd + ["shell"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self.proc

    def _line(self, records):
        parts = [struct.unpack("<qqHHi", r)[2:] for r in records] + [(EV_SYN, 0, 0)]
        return ("; ".join(f"sendevent {self.node} {t} {c} {v}" for t, c, v in parts) + "\n").encode()

    def _write(self, records):
        with self.lock:
            p = self._pipe()
            try:
                p.stdin.write(self._line(records)); p.stdin.flush()
            except (BrokenPipeError, OSError):
                self.proc = None
                p = self._pipe(); p.stdin.write(self._line(records)); p.stdin.flush()
            self.sent += 1

    def hat(self):
        """Some handhelds report the D-pad as the hat axes (there, BTN_DPAD_* keys written to the node move nothing)."""
        return ABS_NAMES["ABS_HAT0X"] in self.axes and ABS_NAMES["ABS_HAT0Y"] in self.axes

    def hat_records(self, dirs):
        x = ("right" in dirs) - ("left" in dirs); y = ("down" in dirs) - ("up" in dirs)
        return [event(EV_ABS, ABS_NAMES["ABS_HAT0X"], x), event(EV_ABS, ABS_NAMES["ABS_HAT0Y"], y)]

    def split(self, buttons):
        names = [str(b).lower() for b in buttons]
        if self.node is None:
            self.discover()
        if self.hat():
            dirs = {n for n in names if n in ("up", "down", "left", "right")}
            return dirs, [self.code(n) for n in names if n not in dirs]
        return set(), [self.code(n) for n in names]

    def code(self, name):
        n = str(name).lower()
        if n not in BUTTONS:
            raise ValueError(f"unknown pad button {name!r}: {sorted(BUTTONS)}")
        c = BUTTONS[n]
        if self.node is None:
            self.discover()
        if c not in self.keys:
            raise ValueError(f"the pad {self.name} has no {name} button")
        return c

    def _axis(self, code, v):
        lo, hi = self.axes[code]
        v = max(-1.0, min(1.0, float(v)))
        if lo < 0:
            return round(v * (hi if v >= 0 else -lo))
        return round(lo + max(0.0, v) * (hi - lo))

    def stick_records(self, sticks):
        recs = []
        plan = {"lx": "ABS_X", "ly": "ABS_Y", "rx": "ABS_Z", "ry": "ABS_RZ", "lt": "ABS_BRAKE", "rt": "ABS_GAS"}
        for k, v in sticks.items():
            if k not in plan:
                raise ValueError(f"unknown stick axis {k!r}: lx ly (left stick), rx ry (right stick), lt rt (analog triggers), each -1..1 (triggers 0..1)")
            c = ABS_NAMES[plan[k]]
            if c not in self.axes and k == "rx" and ABS_NAMES["ABS_RX"] in self.axes:
                c = ABS_NAMES["ABS_RX"]
            if c not in self.axes and k == "ry" and ABS_NAMES["ABS_RY"] in self.axes:
                c = ABS_NAMES["ABS_RY"]
            if c not in self.axes:
                raise ValueError(f"the pad {self.name} has no axis for {k}")
            self.sticks[k] = float(v)
            recs.append(event(EV_ABS, c, self._axis(c, v)))
        return recs

    def set_state(self, held=None, sticks=None):
        """Continuous state: held = the full set of buttons kept down (others released); sticks = positions that stay until changed."""
        with self.lock:
            recs = []
            if held is not None:
                dirs, codes = self.split(held)
                want = set(codes)
                recs += [event(EV_KEY, c, 0) for c in self.held - want] + [event(EV_KEY, c, 1) for c in want - self.held]
                self.held = want
                if dirs != self.dirs:
                    self.dirs = dirs; recs += self.hat_records(dirs)
            if sticks:
                recs += self.stick_records(sticks)
            if recs:
                self._write(recs)

    def press(self, buttons, hold_ms=90, sticks=None):
        """Tap buttons together (a chord), optionally with a stick position for the duration; held buttons stay held."""
        with self.lock:
            dirs, codes = self.split(buttons)
            saved = dict(self.sticks) if sticks else None
            recs = [event(EV_KEY, c, 1) for c in codes if c not in self.held]
            if dirs:
                recs += self.hat_records(self.dirs | dirs)
            if sticks:
                recs += self.stick_records(sticks)
            if recs:
                self._write(recs)
        time.sleep(max(0, min(int(hold_ms), 5000)) / 1000)
        with self.lock:
            recs = [event(EV_KEY, c, 0) for c in codes if c not in self.held]
            if dirs:
                recs += self.hat_records(self.dirs)
            if saved:
                recs += self.stick_records({k: saved[k] for k in sticks})
            if recs:
                self._write(recs)

    def release_all(self):
        with self.lock:
            if self.node is None:
                return
            recs = [event(EV_KEY, c, 0) for c in self.held]
            self.held = set()
            if self.hat():
                self.dirs = set(); recs += self.hat_records(set())
            zero = {k: 0.0 for k in self.sticks if k in ("lx", "ly", "rx", "ry", "lt", "rt")}
            try:
                recs += self.stick_records({k: v for k, v in zero.items() if self._has(k)})
            except ValueError:
                pass
            if recs:
                self._write(recs)

    def _has(self, k):
        plan = {"lx": "ABS_X", "ly": "ABS_Y", "rx": "ABS_Z", "ry": "ABS_RZ", "lt": "ABS_BRAKE", "rt": "ABS_GAS"}
        return ABS_NAMES[plan[k]] in self.axes

    def state(self):
        return {"node": self.node, "name": self.name, "dpad": "hat" if self.hat() else "keys",
                "held": sorted({n for n, c in BUTTONS.items() if c in self.held} | self.dirs),
                "sticks": {k: round(v, 3) for k, v in self.sticks.items()}, "writes": self.sent}

    def close(self):
        try:
            self.release_all()
        finally:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
                self.proc.kill()
            self.proc = None


class Feed:
    """Newest decoded frame of the device's screen, kept in memory; screenrecord restarted every time it ends (180 s limit)."""

    def __init__(self, adb_cmd, device_size, width=960):
        dw, dh = device_size
        self.adb_cmd = adb_cmd
        self.device_size = (dw, dh)
        self.w = int(width) // 2 * 2
        self.h = round(self.w * dh / dw) // 2 * 2
        self.lock = threading.Condition()
        self.latest = None                     # (seq, arrival monotonic, PIL image)
        self.seq = 0
        self.history = collections.deque()     # (seq, arrival, image), sampled
        self.last_hist = 0.0
        self.stop = threading.Event()
        self.error = None
        self.restarts = 0
        self.procs = []
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop.is_set():
            rec = subprocess.Popen(self.adb_cmd + ["exec-out", "screenrecord", "--output-format=h264", "--size", f"{self.w}x{self.h}",
                                                   "--bit-rate", "8000000", "--time-limit", "180", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            # "-fflags nobuffer" makes ffmpeg decode nothing from screenrecord's stream, so only low_delay is set
            dec = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-flags", "low_delay", "-probesize", "2048", "-analyzeduration", "0",
                                    "-f", "h264", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                                   stdin=rec.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            rec.stdout.close()
            self.procs = [rec, dec]
            size = self.w * self.h * 3
            got = 0
            try:
                while not self.stop.is_set():
                    buf = dec.stdout.read(size)
                    if not buf or len(buf) < size:
                        break
                    got += 1
                    if got == 1:
                        self.error = None             # an old "no frames" error does not stick once frames flow again
                    im = Image.frombytes("RGB", (self.w, self.h), buf)
                    now = time.monotonic()
                    with self.lock:
                        self.seq += 1
                        self.latest = (self.seq, now, im)
                        if now - self.last_hist >= 0.15:
                            self.history.append((self.seq, now, im)); self.last_hist = now
                            while self.history and (len(self.history) > 40 or now - self.history[0][1] > 6.0):
                                self.history.popleft()
                        self.lock.notify_all()
            finally:
                for p in (dec, rec):
                    if p.poll() is None:
                        p.kill()
            if self.stop.is_set():
                break
            self.restarts += 1
            if got == 0:
                self.error = "screenrecord gave no frames (screen off, a protected screen, or screenrecord missing)"
                time.sleep(2)

    def frame(self, max_age_ms=None):
        with self.lock:
            return self.latest

    def wait_frame(self, after_seq, timeout):
        end = time.monotonic() + timeout
        with self.lock:
            while (self.latest is None or self.latest[0] <= after_seq) and time.monotonic() < end:
                self.lock.wait(max(0.01, end - time.monotonic()))
            return self.latest

    def burst(self, lookback_ms):
        now = time.monotonic()
        with self.lock:
            return [h for h in self.history if now - h[1] <= lookback_ms / 1000]

    def status(self):
        f = self.latest
        return {"status": "live" if f and time.monotonic() - f[1] < 600 else ("starting" if not self.error else "unavailable"),
                "size": [self.w, self.h], "seq": f[0] if f else 0, "age_ms": round((time.monotonic() - f[1]) * 1000) if f else None,
                "history_frames": len(self.history), "restarts": self.restarts, "error": self.error,
                "note": "the device sends a new frame only when its screen changes: a high age_ms on a still screen is normal"}

    def close(self):
        self.stop.set()
        for p in self.procs:
            if p.poll() is None:
                p.kill()


def meter_value(im, spec):
    """How full a HUD bar is, 0..1, read from one frame in about a millisecond, no picture
    sent anywhere. The share of the region's columns that hold the bar's colour (color [r, g, b] within tolerance, summed absolute
    difference), or lit pixels (min_brightness) when no colour is given; a column counts when column_share of its rows match. Works for a
    bar that drains from either side."""
    a = np.asarray(im.crop(tuple(spec["region"])).convert("RGB"), dtype=np.int16)
    if a.size == 0:
        return None
    if spec.get("color"):
        hit = np.abs(a - np.array(spec["color"][:3], dtype=np.int16)).sum(axis=2) <= int(spec.get("tolerance", 90))
    else:
        hit = a.mean(axis=2) >= int(spec.get("min_brightness", 150))
    return round(float((hit.mean(axis=0) >= float(spec.get("column_share", 0.3))).mean()), 3)


def read_meters(im, specs):
    return {s["name"]: meter_value(im, s) for s in specs} if im is not None and specs else {}


def region_delta(a, b, box):
    if a is None or b is None or a.size != b.size:
        return None
    return ImageStat.Stat(ImageChops.difference(a.crop(box), b.crop(box)).convert("L")).mean[0] / 255.0


class PadJob:
    """One long steerable job for a pad: actions repeated with held buttons and stick positions,
    stop rules checked on the live feed between actions, steered with update while it runs."""

    def __init__(self, pad, feed, ocr_fn, actions, held, sticks, interval_ms, max_ms, stops, pause_while=None, meters=None, reactions=None):
        self.pad, self.feed, self.ocr = pad, feed, ocr_fn
        # Reflexes: meters (HUD bars read every round) and reactions = {name, meter, below | drop, do: actions, cooldown_ms}: when the
        # rule holds, its actions run INSTEAD of the round's actions (a block when my bar drops, a finisher when theirs is low).
        self.meters = list(meters or []); self.reactions = list(reactions or [])
        self.values = {}; self.prev_values = {}; self.low = {}; self.fired = collections.Counter(); self.last_fire = {}; self.streak = collections.Counter()
        self.actions, self.interval = list(actions), int(interval_ms)
        self.held_req, self.sticks_req = list(held or []), dict(sticks or {})
        self.max_ms = int(max_ms); self.stops = list(stops); self.pause_rule = pause_while
        self.lock = threading.Lock(); self.dirty = True
        self.iterations = 0; self.actions_sent = 0; self.paused_ms = 0
        self.state = "running"; self.reason = None; self.matched = None
        self.t0 = time.monotonic(); self.cancel = threading.Event()
        f = feed.frame() if feed else None
        self.base = f[2] if f else None
        self.prev = self.base
        self.thread = threading.Thread(target=self.run, daemon=True); self.thread.start()

    def update(self, actions=None, held=None, sticks=None, interval_ms=None, reactions=None):
        with self.lock:
            if reactions is not None:
                self.reactions = list(reactions)
            if actions is not None:
                self.actions = list(actions)
            if held is not None:
                self.held_req = list(held)
            if sticks is not None:
                self.sticks_req.update(sticks)
            if interval_ms is not None:
                self.interval = int(interval_ms)
            self.dirty = True

    def check(self, rule, im):
        kind = rule["kind"]
        if kind == "timeout":
            return (time.monotonic() - self.t0) * 1000 >= int(rule.get("after_ms", 0))
        if kind == "meter":
            v = self.values.get(rule.get("meter"))
            return v is not None and (("below" in rule and v <= float(rule["below"])) or ("above" in rule and v >= float(rule["above"])))
        if im is None:
            return False
        box = tuple(rule.get("region") or (0, 0, im.width, im.height))
        if kind == "visual_change":
            ref = self.base if rule.get("compare") == "baseline" else self.prev
            d = region_delta(ref, im, box)
            return d is not None and d >= float(rule.get("threshold", 0.045))
        if kind == "text":
            text = self.ocr(im.crop(box)).lower()
            want = rule.get("contains", "").lower()
            if rule.get("match_mode") == "whole_word":
                return bool(re.search(r"(?<![a-z0-9])" + re.escape(want) + r"(?![a-z0-9])", text))
            return want in text
        return False

    def run(self):
        try:
            while not self.cancel.is_set():
                if (time.monotonic() - self.t0) * 1000 >= self.max_ms:
                    self.state, self.reason = "done", "max_duration"; break
                with self.lock:
                    if self.dirty:
                        self.pad.set_state(held=self.held_req, sticks=self.sticks_req or None); self.dirty = False
                    acts, gap = list(self.actions), self.interval
                f = self.feed.frame() if self.feed else None
                im = f[2] if f else None
                if self.pause_rule and im is not None and self.check({**self.pause_rule, "compare": "baseline"}, im):
                    self.pad.set_state(held=[]); self.dirty = True
                    time.sleep(0.1); self.paused_ms += 100; continue
                if self.meters and im is not None:
                    self.prev_values, self.values = self.values, read_meters(im, self.meters)
                    for k, v in self.values.items():
                        if v is not None:
                            self.low[k] = min(self.low.get(k, v), v)
                hit = None
                for r in self.stops:   # a stop must hold for `frames` rounds in a row (a KO flash or a round wipe reads as an empty bar for one frame)
                    if self.check(r, im):
                        self.streak[r.get("name")] += 1
                        if self.streak[r.get("name")] >= int(r.get("frames", 1)):
                            hit = r; break
                    else:
                        self.streak[r.get("name")] = 0
                if hit:
                    self.state, self.reason, self.matched = "done", "stop", hit.get("name"); break
                self.prev = im
                react = self.reaction()
                if react:
                    acts = react.get("do", [])
                for a in acts:
                    if self.cancel.is_set():
                        break
                    self.pad.press(a.get("buttons", []), a.get("hold_ms", 90), a.get("sticks"))
                    self.actions_sent += 1
                    time.sleep(gap / 1000)
                self.iterations += 1
        except Exception as exc:
            self.state, self.reason = "error", f"{type(exc).__name__}: {exc}"
        finally:
            if self.cancel.is_set() and self.state == "running":
                self.state, self.reason = "cancelled", "cancelled"
            try:
                self.pad.set_state(held=[])
                self.pad.release_all()
            except Exception:
                pass

    def reaction(self):
        now = time.monotonic()
        with self.lock:
            rules = list(self.reactions)
        for r in rules:
            m = r.get("meter"); v = self.values.get(m); pv = self.prev_values.get(m)
            if v is None or (now - self.last_fire.get(r.get("name"), 0)) * 1000 < int(r.get("cooldown_ms", 400)):
                continue
            if ("below" in r and v <= float(r["below"])) or ("above" in r and v >= float(r["above"])) or \
                    ("drop" in r and pv is not None and pv - v >= float(r["drop"])):
                self.fired[r.get("name")] += 1; self.last_fire[r.get("name")] = now
                return r
        return None

    def status(self):
        el = (time.monotonic() - self.t0) * 1000
        return {"status": self.state, "reason": self.reason, "matched": self.matched, "iterations": self.iterations,
                "actions_sent": self.actions_sent, "elapsed_ms": round(el), "remaining_ms": max(0, round(self.max_ms - el)),
                "paused_ms": self.paused_ms, "actions": self.actions, "held": self.held_req, "sticks": self.sticks_req, "interval_ms": self.interval,
                **({"meters": self.values, "meters_low": self.low} if self.meters else {}),
                **({"reactions_fired": dict(self.fired)} if self.reactions else {})}
