# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Virtual Linux kernel gamepads (/dev/uinput) driven directly through MCP calls.

Actions:
  start   count 1..4  — create virtual pads via mpad_backend.py (requires sudo -n)
  press   commands    — live presses/holds/releases/stick commands copied to all pads
                        or targeted with a 'P<n> ' prefix (no timed scripts)
  status              — running pads and applied event counts
  stop                — release held buttons, terminate backend, remove devices

Every dispatched command is timestamped in skill_calls.log and every applied
kernel event is timestamped in padK.log.
"""
import os, subprocess, sys, threading, time, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mpad_backend.py")
# Only buttons implemented by mpad_backend.BTN are accepted; others are rejected before dispatch.
BACKEND_BTN = {"A", "B", "X", "Y", "L1", "Z", "L", "R", "SELECT", "START", "UP", "DOWN", "LEFT", "RIGHT"}
ALIAS = {"LB": "L", "RB": "R", "BACK": "SELECT"}


def button(name):
    n = ALIAS.get(name.upper(), name.upper())
    if n not in BACKEND_BTN: raise ValueError("button %r is not implemented by the kernel pads (have %s; aliases %s)" % (name, sorted(BACKEND_BTN), ALIAS))
    return n


class Bank:
    def __init__(self):
        self.lock = threading.Lock(); self.proc = None; self.dir = None; self.count = 0; self.sent = 0
        self.log = None; self._sync_seq = 0

    def _stamp(self, pad, cmd):
        self.log.write("%d P%d %s\n" % (time.time_ns(), pad, cmd)); self.log.flush(); self.sent += 1

    def _write(self, pad, cmd, wire=None):
        with open(os.path.join(self.dir, "pad%d.fifo" % pad), "w") as f:
            f.write((wire if wire is not None else cmd) + "\n"); f.flush()
        self._stamp(pad, cmd)

    def start(self, count, directory=None):
        if self.proc and self.proc.poll() is None: raise ValueError("pads already running (%d); stop first" % self.count)
        if not 1 <= count <= 4: raise ValueError("count must be 1..4")
        self.dir = directory or tempfile.mkdtemp(prefix="aetherion-pads-")
        os.makedirs(self.dir, exist_ok=True)
        self.proc = subprocess.Popen(["sudo", "-n", sys.executable, "-I", BACKEND, str(count), self.dir], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        ready = []
        deadline = time.time() + 15
        while len(ready) < count and time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                if self.proc.poll() is not None: break
                continue
            if "ready" in line: ready.append(line.strip())
        if len(ready) < count:
            self.proc.kill(); self.proc = None
            raise RuntimeError("only %d of %d pads came up (sudo -n python3 mpad_backend.py): %s" % (len(ready), count, ready))
        self.count = count; self.sent = 0; self.log = open(os.path.join(self.dir, "skill_calls.log"), "a", encoding="utf-8")
        return {"dir": self.dir, "pads": ready, "skill_calls_log": os.path.join(self.dir, "skill_calls.log")}

    def press(self, commands):
        self._need()
        out, plan = [], []
        for c in commands:   # check every command before any is sent: a bad one must not leave the earlier ones half applied
            f = c.split()
            if f and f[0] in ("press", "down", "up", "stick"): targets = range(1, self.count + 1)   # no pad named: copy to every started pad
            elif len(f) >= 3 and f[0].upper().startswith("P") and f[0][1:].isdigit() and 1 <= int(f[0][1:]) <= self.count: targets = [int(f[0][1:])]; f = f[1:]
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
            plan.append((c, targets, cmd))
        for c, targets, cmd in plan:
            target_list = list(targets)
            with self.lock:
                wire = cmd
                if len(target_list) > 1:
                    self._sync_seq += 1
                    wire = "sync %d %d %s" % (self._sync_seq, len(target_list), cmd)
                for k in target_list: self._write(k, cmd, wire=wire)
            out.append(c)
        return {"sent": len(out), "pads": self.count}

    def status(self):
        up = bool(self.proc and self.proc.poll() is None)
        r = {"running": up, "pads": self.count if up else 0, "dir": self.dir, "commands_sent": self.sent}
        if self.dir and os.path.isdir(self.dir):
            r["applied_events"] = {n: sum(1 for _ in open(os.path.join(self.dir, n))) for n in sorted(os.listdir(self.dir)) if n.endswith(".log")}
        return r

    def stop(self):
        if self.proc and self.proc.poll() is None:
            for k in range(1, self.count + 1):
                try:
                    for b in ("RIGHT", "LEFT", "UP", "DOWN", "A", "B", "START"): self._write(k, "up " + b)
                    self._write(k, "quit")
                except OSError: pass
            try: self.proc.wait(5)
            except subprocess.TimeoutExpired: subprocess.run(["sudo", "-n", "kill", str(self.proc.pid)])
        r = self.status(); self.proc = None
        if self.log: self.log.close(); self.log = None
        return r

    def _need(self):
        if not (self.proc and self.proc.poll() is None): raise ValueError("no pads: call pads action=start first")


BANK = Bank()


def call(action, **a):
    if action == "start": return BANK.start(int(a.get("count", 2)), a.get("dir"))
    if action == "press": return BANK.press(a["commands"])
    if action == "status": return BANK.status()
    if action == "stop": return BANK.stop()
    raise ValueError("unknown pads action %r" % action)
