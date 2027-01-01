#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""remote.py USER@HOST [--guard NAME]: the Windows computer-use agent of another machine as a stdio MCP server here.

Register each Windows machine as its own MCP server (MCP client configuration):
  windows-desktop -> python3 remote.py user@windows-host
  shared-windows  -> python3 remote.py user@shared-pc --guard workstation
Everything (capture, encoding, OCR, live feed, picture ring) runs ON that machine; this end only relays stdio over LAN ssh.
Every client line is re-sent as one pure-ASCII JSON line (PowerShell decodes its stdin with the console code page, so non-ASCII
text travels as \\u escapes); replies come back unchanged except for staging MP4 clips locally. With --guard NAME it also attaches a temporary quiet-hours exception for
machine NAME (client-side file, see wincu_exception.py) to every tools/call as params._meta["aetherion/quiet_hours_exception"],
read fresh on each call; whatever a client put there itself is removed first. The machine's agent decides with its own clock.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "common"))
from clip_relay import stage_reply

META_KEY = "aetherion/quiet_hours_exception"
CLIP_META_KEY = "aetherion/stage_clips"
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=20", "-o", "LogLevel=ERROR"]
# sshd lands in PowerShell 5.1, whose host owns stdin: only its $input pipeline streams every line (see agent/relay.ps1).
REMOTE = '$input | & ([scriptblock]::Create([IO.File]::ReadAllText("$env:LOCALAPPDATA\\AetherionWinCU\\relay.ps1")))'
STATE = Path(os.environ.get("AETHERION_WINCU_STATE", Path.home() / ".config" / "aetherion"))
LOG = Path(os.environ.get("AETHERION_WINCU_LOG", Path.home() / ".local" / "state" / "aetherion" / "wincu-exceptions.log"))


def exception_file(machine):
    return STATE / f"{machine}-headed-exception.json"


def current_exception(machine, now=None):
    """Temporary quiet-hours exception for this machine if active, else None."""
    now = time.time() if now is None else now
    try:
        data = json.loads(exception_file(machine).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not str(data.get("reason", "")).strip():
        return None
    try:
        expires = float(data["expires_ms"])
    except (KeyError, TypeError, ValueError):
        return None
    if expires <= now * 1000:
        return None
    return {"reason": str(data["reason"]), "expires_ms": expires, "set_by": str(data.get("set_by", "?")),
            "set_at": str(data.get("set_at", ""))}


def log(line):
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as stream:
            stream.write(time.strftime("%Y-%m-%dT%H:%M:%S%z ") + line + "\n")
    except OSError:
        pass


def rewrite(line, machine, last_used):
    """One client line -> the ASCII line to forward. With a machine name: strips any client-supplied exception, attaches the client's own."""
    if not line.strip():
        return "", last_used
    try:
        msg = json.loads(line)
    except ValueError:
        return line.encode("ascii", "backslashreplace").decode("ascii").rstrip("\r\n") + "\n", last_used
    if not isinstance(msg, dict) or msg.get("method") != "tools/call":
        return json.dumps(msg, separators=(",", ":")) + "\n", last_used
    params = msg.get("params")
    if not isinstance(params, dict):
        return json.dumps(msg, separators=(",", ":")) + "\n", last_used
    args = params.get("arguments")
    stage = params.get("name") == "live_clip" or (isinstance(args, dict) and isinstance(args.get("clip"), dict))
    if not stage and machine is None:
        return json.dumps(msg, separators=(",", ":")) + "\n", last_used
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    if stage:
        meta[CLIP_META_KEY] = True
    if machine is not None:
        meta.pop(META_KEY, None)
    exc = current_exception(machine) if machine is not None else None
    if exc:
        meta[META_KEY] = exc
        key = (exc["reason"], exc["expires_ms"])
        if key != last_used:
            log(f"{machine}: exception attached to calls (reason={exc['reason']!r}, expires_ms={int(exc['expires_ms'])}, set_by={exc['set_by']})")
            last_used = key
    params["_meta"] = meta
    return json.dumps(msg, separators=(",", ":")) + "\n", last_used


class Relay:
    """Client stdin -> ssh (rewritten), ssh stdout -> client stdout, and the bookkeeping that keeps a session alive.

    Requests in flight are remembered. If the agent restarts (relay.ps1 says aetherion/agent_restarted) or the ssh connection
    drops (it is reopened at the next client line), every request the old agent never answered is answered here with an error
    saying so, instead of leaving the client waiting for its own timeout. While a request is older than PING_AFTER seconds a
    private ping is sent now and then: it is what makes relay.ps1 notice a dead agent while the client waits.
    """
    PING_AFTER = 8.0
    PING_ID = "aetherion-relay-ping"

    def __init__(self, cmd, machine, out=None, spawn=None):
        self.cmd = cmd
        self.machine = machine
        self.out = out or sys.stdout.buffer
        self.spawn = spawn or (lambda c: subprocess.Popen(c, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        self.lock = threading.Lock()      # client stdout and the pending table
        self.wlock = threading.Lock()     # writes to ssh (client lines and pings come from two threads)
        self.pending = {}          # json id text -> (id value, sent at)
        self.last_used = None
        self.last_ping = 0.0
        self.pings = 0
        self.child = None
        self.closing = False

    # -- output ---------------------------------------------------------------------------------------------------------
    def emit(self, obj):
        with self.lock:
            self.out.write((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            self.out.flush()

    def fail_pending(self, why, keep=None):
        with self.lock:
            lost = [v for k, v in self.pending.items() if k != keep]
            self.pending = {k: v for k, v in self.pending.items() if k == keep}
        for ident, _ in lost:
            self.emit({"jsonrpc": "2.0", "id": ident, "result": {"content": [{"type": "text", "text": why}], "isError": True}})
        return len(lost)

    HEAD = re.compile(rb'^\{"jsonrpc":"2\.0","id":(-?\d+|"(?:[^"\\]|\\.)*")')

    def on_reply_line(self, raw):
        """One line from the agent side. Returns the bytes to pass on to the client (b"" to drop).

        A reply with a picture is megabytes of base64: its id is read from the head of the line (the agent always writes
        {"jsonrpc":"2.0","id":...) instead of parsing the whole line, so the client relay stays at low CPU usage."""
        head = self.HEAD.match(raw)
        if head:
            ident = json.loads(head.group(1))
            if isinstance(ident, str) and ident.startswith(self.PING_ID):
                return b""
            with self.lock:
                self.pending.pop(json.dumps(ident), None)
            raw = stage_reply(raw)
            return raw
        try:
            msg = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(msg, dict):
            return raw
        if msg.get("method") == "aetherion/agent_restarted":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            keep = json.dumps(params["keep"]) if params.get("keep") is not None else None
            self.fail_pending(f"The Windows computer-use agent on {self.cmd[-2] if len(self.cmd) > 1 else 'the machine'} restarted while "
                              "this call was running; the call is lost (it may or may not have acted - look before repeating input). "
                              "Window attachments and feeds were reset: list_windows and attach_window again.", keep)
            return b""
        ident = msg.get("id")
        if isinstance(ident, str) and ident.startswith(self.PING_ID):
            return b""
        if ident is not None and ("result" in msg or "error" in msg):
            with self.lock:
                self.pending.pop(json.dumps(ident), None)
            raw = stage_reply(raw)
        return raw

    def pump(self, child):
        for raw in iter(child.stdout.readline, b""):
            data = self.on_reply_line(raw)
            if data:
                with self.lock:
                    self.out.write(data)
                    self.out.flush()
        # The connection ended. Unless we are closing, the next client line reopens it.
        if not self.closing:
            self.fail_pending("The ssh connection to the Windows machine closed while this call was running; the call is lost "
                              "(it may or may not have acted - look before repeating input). The next call reconnects.")

    # -- input ----------------------------------------------------------------------------------------------------------
    def ensure_child(self):
        if self.child is None or self.child.poll() is not None:
            self.child = self.spawn(self.cmd)
            threading.Thread(target=self.pump, args=(self.child,), daemon=True).start()
        return self.child

    def send(self, line):
        data = line.encode("utf-8")
        with self.wlock:
            child = self.ensure_child()
            try:
                child.stdin.write(data)
                child.stdin.flush()
            except (BrokenPipeError, OSError):
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                child = self.ensure_child()
                child.stdin.write(data)
                child.stdin.flush()

    def client_line(self, raw):
        line, self.last_used = rewrite(raw, self.machine, self.last_used)
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            msg = None
        if isinstance(msg, dict) and msg.get("id") is not None and "method" in msg:
            with self.lock:
                self.pending[json.dumps(msg["id"])] = (msg["id"], time.time())
        self.send(line)

    def heartbeat(self):
        while not self.closing:
            time.sleep(2)
            now = time.time()
            with self.lock:
                old = any(now - sent > self.PING_AFTER for _, sent in self.pending.values())
            if old and now - self.last_ping > self.PING_AFTER:
                self.last_ping = now
                self.pings += 1
                try:
                    self.send(json.dumps({"jsonrpc": "2.0", "id": f"{self.PING_ID}-{self.pings}", "method": "ping"}) + "\n")
                except OSError:
                    pass

    def run(self, stdin=None):
        threading.Thread(target=self.heartbeat, daemon=True).start()
        try:
            for raw in (stdin or sys.stdin.buffer):
                self.client_line(raw.decode("utf-8", "replace"))
        except KeyboardInterrupt:
            pass
        finally:
            self.closing = True
            child = self.child
            if child is not None:
                try:
                    child.stdin.close()
                except OSError:
                    pass
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
        return 0


def main(argv):
    import argparse
    import re
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("--guard")
    parser.add_argument("--pipe", help="Connect to a side-by-side agent through the scratch relay")
    args = parser.parse_args(argv[1:])
    command = REMOTE
    if args.pipe is not None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", args.pipe):
            parser.error("invalid pipe name")
        command = REMOTE.replace("\\AetherionWinCU\\", "\\AetherionWinCU-dev\\") + " -RequestedPipe '" + args.pipe + "'"
    ssh = SSH if os.environ.get("AETHERION_CU_SSH_NO_CONFIG") != "1" else SSH[:1] + ["-F", "/dev/null"] + SSH[1:]
    return Relay(ssh + [args.host, command], args.guard).run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
