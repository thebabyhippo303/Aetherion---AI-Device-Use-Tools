# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Test fixture for test_runner.py: an MCP stdio server that touches no desktop or device. It answers with made-up
pictures and clips and writes what it was asked into the folder $FAKE_DIR."""
import base64
import json
import os
import signal
import struct
import sys
import time
import zlib
from pathlib import Path

TOOLS = ["shot", "clip", "slow", "stubborn", "fail", "long_text", "exit", "pad", "start_pad_job", "cancel_pad_job", "pads"]


def png(number):
    """A one-pixel picture whose red value is `number`, so a test can tell which pictures were sent."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, number % 256, 0, 0]))) + chunk(b"IEND", b""))


def say(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def text(value):
    return {"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}


def main():
    folder = Path(os.environ["FAKE_DIR"])
    (folder / "pid").write_text(str(os.getpid()))
    (folder / "env.json").write_text(json.dumps(sorted(os.environ)))
    shots = 0
    print("a banner that is not protocol", flush=True)
    for line in sys.stdin:
        message = json.loads(line)
        method, number, params = message.get("method"), message.get("id"), message.get("params") or {}
        if number is None:
            continue
        if method == "initialize":
            say({"jsonrpc": "2.0", "method": "notifications/message", "params": {}})
            say({"jsonrpc": "2.0", "id": number, "result": {"serverInfo": {"name": "fake", "version": "0"}}})
            continue
        if method == "tools/list":   # two pages
            first = not params.get("cursor")
            result = {"tools": [{"name": n, "description": n, "inputSchema": {"type": "object", "properties": {}}}
                                for n in (TOOLS[:3] if first else TOOLS[3:])]}
            if first:
                result["nextCursor"] = "2"
            say({"jsonrpc": "2.0", "id": number, "result": result})
            continue
        name, arguments = params.get("name"), params.get("arguments") or {}
        with (folder / "calls.jsonl").open("a") as stream:
            stream.write(json.dumps([name, arguments]) + "\n")
        result = {"content": [text({"ok": name})]}
        if name == "shot":
            shots += 1
            result = {"content": [text({"shot": shots}),
                                  {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png(shots)).decode()}]}
        elif name == "clip":
            body = {"clip_path": arguments.get("path", str(folder / "clip.mp4"))}
            if arguments.get("inline"):
                body["_clip_b64"] = base64.b64encode(b"inline clip bytes").decode()
            if arguments.get("nested"):
                body = {"status": "event", "clip": body}
            result = {"content": [text(body)], "structuredContent": body}
        elif name in ("slow", "stubborn"):
            if name == "stubborn":
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            (folder / "busy").write_text(name)
            time.sleep(120)
        elif name == "fail":
            result = {"content": [text("it went wrong")], "isError": True}
        elif name == "long_text":
            result = {"content": [text("x" * 500)]}
        elif name == "exit":
            sys.exit(7)
        say({"jsonrpc": "2.0", "id": number, "result": result})


if __name__ == "__main__":
    main()
