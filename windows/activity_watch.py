#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""activity_watch.py HOST [--guard NAME] [--every 20] [--log FILE]: watch a Windows machine for a person using it, without any input.
Talks to the machine's computer-use server through remote.py (the same relay the agents use) and calls only guard_status and
list_windows every N seconds. Writes one line when something changes: someone starts or stops using it (last input < 60 s), the front
window's app changes, or the title of a watched window (default: Notepad) changes. Read-only passive activity monitor.
  activity_watch.py user@windows-host --guard workstation --log activity.log
"""
import json, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent

def arg(n, d):
    return sys.argv[sys.argv.index(n) + 1] if n in sys.argv else d

def main():
    host = sys.argv[1]; every = float(arg("--every", "20")); log = arg("--log", None); guard = arg("--guard", None)
    cmd = ["python3", str(HERE / "remote.py"), host] + (["--guard", guard] if guard else [])
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    n = [0]
    def call(method, params=None):
        n[0] += 1
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n"); p.stdin.flush()
        while True:
            line = p.stdout.readline()
            if not line: raise SystemExit("activity_watch: relay closed")
            j = json.loads(line)
            if j.get("id") == n[0]: return j
    def tool(name):
        r = call("tools/call", {"name": name, "arguments": {}})
        for c in (r.get("result") or {}).get("content", []):
            if c.get("type") == "text":
                try: return json.loads(c["text"])
                except ValueError: return {}
        return {}
    call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "activity_watch", "version": "1"}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"); p.stdin.flush()
    out = open(log, "a", buffering=1) if log else sys.stdout
    last = None
    while True:
        try:
            g = tool("guard_status"); w = tool("list_windows").get("windows", [])
            fg = next((x["title"] for x in w if x.get("focused")), "-")
            np = next((x["title"] + (" (minimized)" if x.get("minimized") else "") for x in w if "notepad" in x.get("app", "").lower()), "no Notepad")
            idle = g.get("user_idle_seconds"); busy = idle is not None and idle < 60
            state = (busy, np, fg.split(" - ")[-1] if busy else fg)   # while in use only the app counts, not every page title
            if state != last:
                out.write(f"{time.strftime('%T')} {'IN USE' if busy else 'idle'} (last input {idle} s ago) | front: {fg[:70]} | sign: {np[:60]}\n")
                last = state
        except Exception as e:
            out.write(f"{time.strftime('%T')} error {e}\n")
        time.sleep(every)

if __name__ == "__main__":
    main()
