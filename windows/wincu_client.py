#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""wincu_client.py: lightweight MCP stdio client for Aetherion Windows computer-use hosts.

  wincu_client.py user@windows-host list_windows '{}'
  wincu_client.py user@windows-host get_screenshot '{"return_image": false}' --save /tmp/shot.png
Starts remote.py over SSH, initializes MCP, calls one or more TOOL JSON pairs in one session,
prints each text result, and with --save writes the inline image of the last call.
"""
import base64
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Client:
    def __init__(self, command, session="aetherion-client", env=None, stderr=None):
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=env, stderr=stderr)
        self.next_id = 0
        self.session = session
        init = self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "aetherion_wincu_client", "version": "1"}})
        self.server = init["result"]["serverInfo"]
        self.notify("notifications/initialized")

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        self.send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def request(self, method, params=None):
        self.next_id += 1
        ident = self.next_id
        self.send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("server closed the connection")
            msg = json.loads(line)
            if msg.get("id") == ident:
                return msg

    def call(self, name, args=None):
        msg = self.request("tools/call", {"name": name, "arguments": args or {}, "_meta": {"aetherion/sessionID": self.session}})
        if "error" in msg:
            raise RuntimeError(msg["error"])
        result = msg["result"]
        text = next((c["text"] for c in result["content"] if c["type"] == "text"), "")
        image = next((c for c in result["content"] if c["type"] == "image"), None)
        data = None
        if not result.get("isError"):
            try:
                data = json.loads(text)
            except ValueError:
                data = None
        return {"error": text if result.get("isError") else None, "data": data, "image": image}

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def main(argv):
    if len(argv) < 3:
        raise SystemExit(__doc__)
    save = None
    guard = None
    pipe = None
    args = list(argv[1:])
    host = args.pop(0)
    clean = []
    i = 0
    while i < len(args):
        if args[i] == "--save" and i + 1 < len(args):
            save = args[i + 1]; i += 2
        elif args[i] == "--guard" and i + 1 < len(args):
            guard = args[i + 1]; i += 2
        elif args[i] == "--pipe" and i + 1 < len(args):
            pipe = args[i + 1]; i += 2
        else:
            clean.append(args[i]); i += 1
    command = [sys.executable, str(HERE / "remote.py"), host]
    if guard:
        command.extend(["--guard", guard])
    if pipe:
        command.extend(["--pipe", pipe])
    client = Client(command)
    if len(clean) % 2:
        clean.append("{}")
    last = None
    for name, payload in zip(clean[::2], clean[1::2]):
        last = client.call(name, json.loads(payload))
        print(json.dumps({"tool": name, "error": last["error"], "result": last["data"], "image": bool(last["image"])}, indent=1)[:6000])
    if save and last and last["image"]:
        Path(save).write_bytes(base64.b64decode(last["image"]["data"]))
        print("saved", save)
    client.close()


if __name__ == "__main__":
    main(sys.argv)
