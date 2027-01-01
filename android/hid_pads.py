# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
# The "pads" tool: N separate game pads ("Aetherion Virtual Pad P1".."PN") made on the device by Android's own `hid` command
# (/system/bin/hid: JSON on stdin registers UHID devices and sends their reports). The adb shell user is in group uhid, so no root and
# nothing installed; the pads exist while the one `adb shell hid -` process lives and vanish when its stdin closes. Each pad is its own
# InputDevice (GAMEPAD | JOYSTICK, its own ControllerNumber).
#   action start  count 1..4              register the pads; returns the dir, device names and their /dev/input nodes
#   action press  commands ["press START 0.2", "down RIGHT", "up RIGHT"]    ONE controller input COPIED to every started pad
#                 commands ["P2 press START 0.2", "P3 down RIGHT", ...]    or one named pad
# No timed scripts: a held button is a live "down", released by a live "up".
#   action status | stop
# Logs: DIR/skill_calls.log  "<ns epoch> P<k> <command>" for every command the tool sent;
#       DIR/padK.log         "<ns epoch> P<k> down A" ... for every event the pad's kernel node really emitted (read back with getevent on the
#                            device), and "error <line> (<reason>)" for a line the pad worker refused (it never dies on one).
import json, os, queue, re, subprocess, tempfile, threading, time

BACKEND_BTN = {"A", "B", "X", "Y", "L1", "Z", "L", "R", "SELECT", "START", "UP", "DOWN", "LEFT", "RIGHT"}
ALIAS = {"LB": "L", "RB": "R", "BACK": "SELECT"}
# HID button n -> Linux BTN_GAMEPAD + n - 1, so bit k gives code 0x130 + k.
BIT = {"A": 0, "B": 1, "X": 3, "Y": 4, "L1": 6, "Z": 7, "L": 8, "R": 9, "SELECT": 10, "START": 11}
DIRS = ("UP", "DOWN", "LEFT", "RIGHT")
HAT = {(0, -1): 0, (1, -1): 1, (1, 0): 2, (1, 1): 3, (0, 1): 4, (-1, 1): 5, (-1, 0): 6, (-1, -1): 7, (0, 0): 8}   # 8 = null (centred)
# Generic Desktop / Game Pad: 16 buttons, a 4-bit hat (+4 bits pad), X and Y 0..255. Report: [btn lo, btn hi, hat, x, y], no report id.
DESCRIPTOR = [0x05, 0x01, 0x09, 0x05, 0xA1, 0x01,
              0x05, 0x09, 0x19, 0x01, 0x29, 0x10, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x10, 0x81, 0x02,
              0x05, 0x01, 0x09, 0x39, 0x15, 0x00, 0x25, 0x07, 0x35, 0x00, 0x46, 0x3B, 0x01, 0x65, 0x14, 0x75, 0x04, 0x95, 0x01, 0x81, 0x42,
              0x75, 0x04, 0x95, 0x01, 0x81, 0x03, 0x65, 0x00,
              0x09, 0x30, 0x09, 0x31, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x02, 0x81, 0x02, 0xC0]
# getevent -l names of what the pads emit -> the pads' button names (BTN_GAMEPAD is how getevent spells BTN_A / BTN_SOUTH)
KERNEL = {"BTN_GAMEPAD": "A", "BTN_SOUTH": "A", "BTN_A": "A", "BTN_EAST": "B", "BTN_B": "B", "BTN_NORTH": "X", "BTN_X": "X", "BTN_WEST": "Y",
          "BTN_Y": "Y", "BTN_TL": "L1", "BTN_TR": "Z", "BTN_TL2": "L", "BTN_TR2": "R", "BTN_SELECT": "SELECT", "BTN_START": "START"}
NAME = "Aetherion Virtual Pad P%d"


def button(name):
    n = ALIAS.get(name.upper(), name.upper())
    if n not in BACKEND_BTN: raise ValueError("button %r is not implemented by the pads (have %s; aliases %s)" % (name, sorted(BACKEND_BTN), ALIAS))
    return n


def check(c, count):
    """One command -> (pad numbers, normalised command). Raises ValueError before anything is sent."""
    f = c.split()
    if f and f[0] in ("press", "down", "up", "stick"): targets = list(range(1, count + 1))   # no pad named: copy to every started pad
    elif len(f) >= 3 and f[0].upper().startswith("P") and f[0][1:].isdigit() and 1 <= int(f[0][1:]) <= count: targets = [int(f[0][1:])]; f = f[1:]
    else: raise ValueError("command %r: want 'press|down|up BTN [sec]' or 'stick X Y' (all pads), or the same with 'P<n> ' in front (one pad)" % c)
    if f[0] == "stick":
        if len(f) != 3 or not all(x.isdigit() and 0 <= int(x) <= 255 for x in f[1:]): raise ValueError("command %r: stick wants X Y in 0..255" % c)
        cmd = " ".join(f)
    elif f[0] == "press" and len(f) in (2, 3):
        cmd = " ".join([f[0], button(f[1])] + f[2:])
        if len(f) == 3:
            try: hold = float(f[2])
            except ValueError: raise ValueError("command %r: hold %r is not a number of seconds" % (c, f[2]))
            if not 0.01 <= hold <= 5.0: raise ValueError("command %r: hold %s s is outside 0.01-5 s" % (c, f[2]))
    elif f[0] in ("down", "up") and len(f) == 2: cmd = " ".join([f[0], button(f[1])])
    else: raise ValueError("command %r: unknown verb %r or wrong number of fields" % (c, f[0]))
    return targets, cmd


class Pad:
    """One pad's state and worker. A press holds only this pad's worker, so pads run side by side."""
    def __init__(self, k, bank):
        self.k = k; self.bank = bank; self.btn = set(); self.x = self.y = 128; self.hat = {}; self.q = queue.Queue()
        self.log = open(os.path.join(bank.dir, "pad%d.log" % k), "a", encoding="utf-8"); self.loglock = threading.Lock()
        self.thread = threading.Thread(target=self.serve, daemon=True); self.thread.start()

    def stamp(self, msg):
        with self.loglock: self.log.write("%d P%d %s\n" % (time.time_ns(), self.k, msg)); self.log.flush()

    def report(self):
        bits = sum(1 << BIT[b] for b in self.btn if b in BIT)
        dx = ("RIGHT" in self.btn) - ("LEFT" in self.btn); dy = ("DOWN" in self.btn) - ("UP" in self.btn)
        self.bank.send({"id": self.k, "command": "report", "report": [bits & 0xFF, bits >> 8, HAT[(dx, dy)], self.x, self.y]})

    def serve(self):
        def _wait(bar):
            if bar is None: return
            try: bar.wait()
            except threading.BrokenBarrierError: pass
        while True:
            item = self.q.get()
            if item is None: return
            if isinstance(item, tuple):
                line, down_b, up_b = item
            else:
                line, down_b, up_b = item, None, None
            p = line.split()
            try:   # a bad line is stamped and skipped; it never ends this worker
                if p[0] == "press" and len(p) >= 2 and p[1] in BACKEND_BTN:
                    hold = float(p[2]) if len(p) > 2 else 0.15
                    if not 0.01 <= hold <= 5.0: raise ValueError("hold %s s is outside 0.01-5" % p[2])
                    _wait(down_b)
                    self.btn.add(p[1]); self.report(); time.sleep(hold)
                    _wait(up_b)
                    self.btn.discard(p[1]); self.report()
                elif p[0] == "stick" and len(p) == 3:
                    x, y = int(p[1]), int(p[2])
                    if not (0 <= x <= 255 and 0 <= y <= 255): raise ValueError("stick wants 0..255")
                    _wait(down_b)
                    self.x, self.y = x, y; self.report()
                elif p[0] in ("down", "up") and len(p) == 2 and p[1] in BACKEND_BTN:
                    _wait(down_b)
                    (self.btn.add if p[0] == "down" else self.btn.discard)(p[1]); self.report()
                else:
                    raise ValueError("unknown command")
            except (ValueError, OSError, IndexError) as e:
                if down_b is not None:
                    try: down_b.abort()
                    except Exception: pass
                if up_b is not None:
                    try: up_b.abort()
                    except Exception: pass
                self.stamp("error %s (%s)" % (line, e))


class Bank:
    def __init__(self, adb_cmd=None):
        self.adb_cmd = adb_cmd; self.lock = threading.Lock(); self.wlock = threading.Lock()
        self.proc = None; self.watch = None; self.dir = None; self.count = 0; self.sent = 0; self.log = None; self.pads = {}; self.nodes = {}

    def send(self, obj):
        with self.wlock:
            if not self.running(): raise OSError("the device's hid process is gone (cable pulled or device asleep): stop, then start again")
            self.proc.stdin.write((json.dumps(obj) + "\n").encode()); self.proc.stdin.flush()

    def running(self):
        return bool(self.proc and self.proc.poll() is None)

    def _stamp(self, pad, cmd):
        self.log.write("%d P%d %s\n" % (time.time_ns(), pad, cmd)); self.log.flush(); self.sent += 1

    def _nodes(self):
        out = subprocess.run(self.adb_cmd + ["shell", "getevent -p"], capture_output=True, text=True, timeout=20).stdout.replace("\r", "")
        return {name: node for node, name in re.findall(r"add device \d+: (\S+)\s+name:\s+\"([^\"]*)\"", out)}

    def _watch(self, k, proc):
        """Every event pad k's kernel node emits, read back on the device, is stamped into padK.log: what the pad APPLIED. One getevent per
        pad (toolbox getevent takes one node, and then prints no node name), in a pty: through a pipe it block-buffers and stamps nothing."""
        for raw in proc.stdout:
            m = re.match(r"(EV_KEY|EV_ABS)\s+(\S+)\s+(\S+)", raw.decode(errors="replace").strip())
            pad = self.pads.get(k)
            if not m or not pad: continue
            kind, code, val = m.groups()
            if kind == "EV_KEY" and code in KERNEL: pad.stamp("%s %s" % ("down" if val == "DOWN" else "up", KERNEL[code]))
            elif kind == "EV_ABS" and code in ("ABS_HAT0X", "ABS_HAT0Y"):   # the d-pad is a hat: logged as button downs and ups
                v = int(val, 16); v = v - (1 << 32) if v >= 1 << 31 else v
                ax = code[-1]; was = pad.hat.get(ax)
                if was: pad.stamp("up %s" % was)
                now = {("X", -1): "LEFT", ("X", 1): "RIGHT", ("Y", -1): "UP", ("Y", 1): "DOWN"}.get((ax, v))
                if now: pad.stamp("down %s" % now)
                pad.hat[ax] = now
            elif kind == "EV_ABS" and code in ("ABS_X", "ABS_Y"): pad.stamp("stick %s %d" % (code[-1], int(val, 16)))

    def start(self, count, directory=None):
        if self.running(): raise ValueError("pads already running (%d); stop first" % self.count)
        if not 1 <= count <= 4: raise ValueError("count must be 1..4")
        before = self._nodes()
        if any(n.startswith("Aetherion Virtual Pad") for n in before): raise ValueError("Aetherion Virtual Pads already exist on the device (another driver owns them): %s" % sorted(n for n in before if n.startswith("Aetherion Virtual Pad")))
        self.dir = directory or tempfile.mkdtemp(prefix="aetherion-android-pads-")
        os.makedirs(self.dir, exist_ok=True)
        self.proc = subprocess.Popen(self.adb_cmd + ["shell", "hid", "-"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Register pads one at a time (waiting for each /dev/input/eventN node before starting the next) so Android's EventHub and player
        # indices never race P4 ahead of P3.
        nodes = {}
        deadline = time.time() + 15
        for k in range(1, count + 1):
            self.send({"id": k, "command": "register", "name": NAME % k, "vid": 0x1209, "pid": 0x6e01, "bus": "usb", "descriptor": DESCRIPTOR})
            pad_deadline = min(deadline, time.time() + 5.0)
            while time.time() < pad_deadline:
                time.sleep(0.15)
                if not self.running(): break
                found = self._nodes()
                if NAME % k in found:
                    nodes[k] = found[NAME % k]
                    break
            if k not in nodes:
                break
        if len(nodes) < count:
            found = self._nodes(); nodes = {k: found[NAME % k] for k in range(1, count + 1) if NAME % k in found}
        if len(nodes) < count:
            self.stop(); raise RuntimeError("only %d of %d pads came up (adb shell hid -): %s" % (len(nodes), count, nodes))
        self.count = count; self.sent = 0; self.nodes = nodes
        self.log = open(os.path.join(self.dir, "skill_calls.log"), "a", encoding="utf-8")
        self.pads = {k: Pad(k, self) for k in nodes}
        self.watch = []
        for k in sorted(nodes):
            w = subprocess.Popen(self.adb_cmd + ["shell", "-tt", "getevent -l " + nodes[k]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.watch.append(w); threading.Thread(target=self._watch, args=(k, w), daemon=True).start()
        time.sleep(1.0)
        for p in self.pads.values(): p.report()   # centre the sticks, nothing held
        return {"dir": self.dir, "pads": ["pad %d ready: %s -> %s" % (k, NAME % k, nodes[k]) for k in sorted(nodes)],
                "skill_calls_log": os.path.join(self.dir, "skill_calls.log")}

    def press(self, commands):
        self._need()
        plan = [(c,) + tuple(check(c, self.count)) for c in commands]   # every command checked before any is sent
        for c, targets, cmd in plan:
            down_b = threading.Barrier(len(targets), timeout=6.0) if len(targets) > 1 else None
            up_b = threading.Barrier(len(targets), timeout=6.0) if (len(targets) > 1 and cmd.startswith("press ")) else None
            with self.lock:
                for k in targets: self.pads[k].q.put((cmd, down_b, up_b)); self._stamp(k, cmd)
        return {"sent": len(plan), "pads": self.count}

    def status(self):
        up = self.running()
        r = {"running": up, "pads": self.count if up else 0, "dir": self.dir, "commands_sent": self.sent, "nodes": {"P%d" % k: n for k, n in self.nodes.items()} if up else {}}
        if self.dir and os.path.isdir(self.dir):
            r["applied_events"] = {n: sum(1 for _ in open(os.path.join(self.dir, n))) for n in sorted(os.listdir(self.dir)) if n.endswith(".log")}
        return r

    def stop(self):
        if self.running():
            for k, p in self.pads.items():
                try:
                    for b in sorted(p.btn): self._stamp(k, "up " + b)
                    p.q.put(None); p.thread.join(6); p.btn.clear(); p.x = p.y = 128; p.report()
                except OSError: pass
            time.sleep(0.4)   # let the watcher stamp the releases
            try: self.proc.stdin.close()   # the hid command unregisters every pad when its input ends
            except OSError: pass
            try: self.proc.wait(5)
            except subprocess.TimeoutExpired: self.proc.kill()
        elif self.proc:
            for p in self.pads.values(): p.q.put(None)
        for w in self.watch or []:
            w.terminate()
        self.watch = None
        r = self.status(); self.proc = None
        for p in self.pads.values(): p.log.close()
        self.pads = {}; self.nodes = {}
        if self.log: self.log.close(); self.log = None
        return r

    def _need(self):
        if not self.running(): raise ValueError("no pads: call pads action=start first")


def call(bank, action, **a):
    if action == "start": return bank.start(int(a.get("count", 2)), a.get("dir"))
    if action == "press": return bank.press(a["commands"])
    if action == "status": return bank.status()
    if action == "stop": return bank.stop()
    raise ValueError("unknown pads action %r" % action)
