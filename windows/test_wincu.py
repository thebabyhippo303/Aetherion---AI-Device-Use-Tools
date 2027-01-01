#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""test_wincu.py: client-side tests of the Windows computer-use relay (no network, no Windows machine needed).

  python3 test_wincu.py
The agent's own checks run on each Windows machine: install.sh runs `AetherionWinCU.exe selftest` there (63 checks: keys, guard
hours and exceptions, JSON, region parsing, frame diffs, OCR on a drawn picture, the picture ring).
"""
import io
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
TMP = tempfile.mkdtemp(prefix="wincu-test-")
os.environ["AETHERION_WINCU_STATE"] = TMP
os.environ["AETHERION_WINCU_LOG"] = str(Path(TMP) / "x.log")
import remote  # noqa: E402
import wincu_exception  # noqa: E402
import screen_cache  # noqa: E402

remote.STATE = Path(TMP)
remote.LOG = Path(TMP) / "x.log"


def call(ident=1, meta=None, name="press_keys"):
    params = {"name": name, "arguments": {"keys": ["Return"]}}
    if meta is not None:
        params["_meta"] = meta
    return json.dumps({"jsonrpc": "2.0", "id": ident, "method": "tools/call", "params": params}) + "\n"


class Rewrite(unittest.TestCase):
    def setUp(self):
        remote.exception_file("workstation").unlink(missing_ok=True)

    def test_ascii_only(self):
        line, _ = remote.rewrite(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "type_text", "arguments": {"text": "héllo ✓"}}}), None, None)
        line.encode("ascii")
        self.assertEqual(json.loads(line)["params"]["arguments"]["text"], "héllo ✓")

    def test_client_cannot_forge_exception(self):
        forged = {remote.META_KEY: {"reason": "me", "expires_ms": 9e15}, "aetherion/sessionID": "s"}
        line, _ = remote.rewrite(call(meta=forged), "workstation", None)
        meta = json.loads(line)["params"]["_meta"]
        self.assertNotIn(remote.META_KEY, meta)
        self.assertEqual(meta["aetherion/sessionID"], "s")

    def test_no_guard_passes_meta_through(self):
        line, _ = remote.rewrite(call(meta={"x": 1}), None, None)
        self.assertEqual(json.loads(line)["params"]["_meta"], {"x": 1})

    def test_clip_opt_in_preserves_session_and_keeps_headed_guard(self):
        for machine, name, args in [(None, "live_clip", {}), ("workstation", "wait_for", {"clip": {}}),
                                    ("workstation", "await_event", {"clip": {}}),
                                    (None, "live_job_status", {"clip": {}}), (None, "update_live_job", {"clip": {}})]:
            with self.subTest(name=name):
                msg = json.loads(call(meta={"aetherion/sessionID": "s", remote.META_KEY: "forged"}, name=name))
                msg["params"]["arguments"] = args
                line, _ = remote.rewrite(json.dumps(msg), machine, None)
                meta = json.loads(line)["params"]["_meta"]
                self.assertIs(meta[remote.CLIP_META_KEY], True)
                self.assertEqual(meta["aetherion/sessionID"], "s")
                if machine:
                    self.assertNotIn(remote.META_KEY, meta)
    def test_exception_attached_and_logged_once(self):
        wincu_exception.main(["on", "--machine", "workstation", "--reason", "scheduled test run", "--minutes", "30", "--by", "TEST"])
        line, used = remote.rewrite(call(), "workstation", None)
        exc = json.loads(line)["params"]["_meta"][remote.META_KEY]
        self.assertEqual(exc["reason"], "scheduled test run")
        self.assertEqual(exc["set_by"], "TEST")
        remote.rewrite(call(2), "workstation", used)
        log = remote.LOG.read_text()
        self.assertEqual(log.count("exception attached"), 1)
        self.assertIn("exception ON by TEST", log)
        wincu_exception.main(["off", "--machine", "workstation", "--by", "TEST"])
        line, _ = remote.rewrite(call(3), "workstation", used)
        self.assertNotIn(remote.META_KEY, json.loads(line)["params"]["_meta"])

    def test_expired_or_reasonless_exception_ignored(self):
        f = remote.exception_file("workstation")
        f.write_text(json.dumps({"reason": "x", "expires_ms": (time.time() - 5) * 1000}))
        self.assertIsNone(remote.current_exception("workstation"))
        f.write_text(json.dumps({"reason": " ", "expires_ms": (time.time() + 500) * 1000}))
        self.assertIsNone(remote.current_exception("workstation"))
        f.write_text("not json")
        self.assertIsNone(remote.current_exception("workstation"))

    def test_exception_limits(self):
        with self.assertRaises(SystemExit):
            wincu_exception.main(["on", "--machine", "workstation", "--reason", "x", "--minutes", str(25 * 60)])
        with self.assertRaises(SystemExit):
            wincu_exception.main(["on", "--machine", "workstation", "--reason", "  ", "--minutes", "5"])


class ClipStaging(unittest.TestCase):
    def test_direct_and_nested_clip_mcp_replies(self):
        raw_mp4 = b"\x00\x00\x00\x18ftypmp42\x00test"
        remote_path = r"C:\Users\dummy\AppData\Local\win-clip-123.mp4"
        relay = remote.Relay([], None)
        with tempfile.TemporaryDirectory() as temp, patch.object(screen_cache, "ROOT", Path(temp)):
            paths = []
            for field in (None, "clip"):
                info = {"clip_path": remote_path, "video_bytes": len(raw_mp4),
                        "_clip_b64": base64.b64encode(raw_mp4).decode("ascii")}
                payload = {field: info, "status": "timeout"} if field else info
                raw = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": [
                    {"type": "text", "text": json.dumps(payload)}, {"type": "image", "data": "preserve"}]}},
                    separators=(",", ":")).encode() + b"\n"
                staged = relay.on_reply_line(raw)
                self.assertNotIn(b"_clip_b64", staged)
                content = json.loads(staged)["result"]["content"]
                body = json.loads(content[0]["text"])
                obj = body[field] if field else body
                self.assertEqual(obj["remote_clip_path"], remote_path)
                path = Path(obj["clip_path"])
                self.assertEqual(path.parent, Path(temp) / "computer-use")
                self.assertEqual(path.read_bytes(), raw_mp4)
                self.assertEqual(content[1]["data"], "preserve")
                paths.append(path)
            self.assertNotEqual(*paths)

    def test_ordinary_reply_passes_through_byte_for_byte(self):
        raw = b'{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"image","data":"AAAA"}]}}\n'
        with patch.object(remote.json, "loads", wraps=json.loads) as loads:
            self.assertIs(remote.Relay([], None).on_reply_line(raw), raw)
            loads.assert_called_once_with(b"1")


class FakeChild:
    """Stands in for the ssh process: lines written to stdin are recorded; replies are pushed with reply()."""
    def __init__(self):
        r, w = os.pipe()
        self.stdout = os.fdopen(r, "rb", buffering=0)
        self._w = os.fdopen(w, "wb", buffering=0)
        self.lines = []
        self.dead = False
        child = self

        class In:
            def write(self, data):
                if child.dead:
                    raise BrokenPipeError
                child.lines.extend(json.loads(x) for x in data.decode().splitlines() if x.strip())

            def flush(self):
                pass

            def close(self):
                pass
        self.stdin = In()

    def reply(self, obj):
        self._w.write((json.dumps(obj) + "\n").encode())

    def die(self):
        self.dead = True
        self._w.close()

    def poll(self):
        return 0 if self.dead else None

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.dead = True


class Out(io.BytesIO):
    def lines(self):
        return [json.loads(x) for x in self.getvalue().decode().splitlines() if x.strip()]


def wait_until(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class RelayTests(unittest.TestCase):
    def make(self):
        self.children = []

        def spawn(cmd):
            c = FakeChild()
            self.children.append(c)
            return c
        self.out = Out()
        return remote.Relay(["ssh", "u@h", "x"], None, out=self.out, spawn=spawn)

    def test_reply_passes_and_clears_pending(self):
        r = self.make()
        r.client_line(call(7))
        self.assertIn("7", r.pending)
        self.children[0].reply({"jsonrpc": "2.0", "id": 7, "result": {"content": []}})
        self.assertTrue(wait_until(lambda: self.out.lines()))
        self.assertEqual(self.out.lines()[0]["id"], 7)
        self.assertEqual(r.pending, {})

    def test_agent_restart_fails_old_calls_but_keeps_the_reconnecting_one(self):
        r = self.make()
        r.client_line(call(1))
        r.client_line(call(2))
        self.children[0].reply({"jsonrpc": "2.0", "method": "aetherion/agent_restarted", "params": {"keep": 2}})
        self.assertTrue(wait_until(lambda: len(self.out.lines()) == 1))
        lost = self.out.lines()[0]
        self.assertEqual(lost["id"], 1)
        self.assertTrue(lost["result"]["isError"])
        self.assertIn("restarted", lost["result"]["content"][0]["text"])
        self.assertIn("2", r.pending)
        self.children[0].reply({"jsonrpc": "2.0", "id": 2, "result": {"content": []}})
        self.assertTrue(wait_until(lambda: len(self.out.lines()) == 2))
        self.assertNotIn("method", self.out.lines()[1])

    def test_pings_are_private(self):
        r = self.make()
        r.client_line(call(1))
        self.children[0].reply({"jsonrpc": "2.0", "id": "aetherion-relay-ping-1", "result": {}})
        self.children[0].reply({"jsonrpc": "2.0", "id": 1, "result": {"content": []}})
        self.assertTrue(wait_until(lambda: len(self.out.lines()) == 1))
        time.sleep(0.1)
        self.assertEqual([m["id"] for m in self.out.lines()], [1])

    def test_heartbeat_pings_only_while_a_call_is_old(self):
        r = self.make()
        r.PING_AFTER = 0.2
        threading.Thread(target=r.heartbeat, daemon=True).start()
        r.client_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        time.sleep(2.5)
        self.assertFalse(any(m.get("method") == "ping" for m in self.children[0].lines))
        r.client_line(call(5))
        self.assertTrue(wait_until(lambda: any(m.get("method") == "ping" for m in self.children[0].lines), 5))
        r.closing = True

    def test_ssh_drop_fails_pending_and_next_line_reconnects(self):
        r = self.make()
        r.client_line(call(1))
        self.children[0].die()
        self.assertTrue(wait_until(lambda: len(self.out.lines()) == 1))
        self.assertIn("ssh connection", self.out.lines()[0]["result"]["content"][0]["text"])
        r.client_line(call(2))
        self.assertEqual(len(self.children), 2)
        self.assertEqual(self.children[1].lines[-1]["id"], 2)


class ToolTable(unittest.TestCase):
    def test_tools_json_matches_the_linux_table(self):
        before = (HERE / "agent" / "tools.json").read_text()
        subprocess.run([sys.executable, str(HERE / "gen_tools.py")], check=True, capture_output=True)
        after = (HERE / "agent" / "tools.json").read_text()
        self.assertEqual(before, after, "agent/tools.json was stale: regenerated it; reinstall the agents")
        names = [t["name"] for t in json.loads(after)]
        self.assertEqual(len(names), len(set(names)))
        for must in ("list_windows", "attach_window", "app_screenshot", "app_click", "get_screenshot", "find", "read_visible_text",
                     "click", "press_key", "press_keys", "type_text", "hold_key", "repeat_key", "nudge_pointer", "act_and_observe",
                     "wait_for", "open_feed", "latest_frame", "watch", "timer", "launch_app", "close_window", "guard_status"):
            self.assertIn(must, names)

    def test_every_tool_is_handled_by_the_agent(self):
        names = [t["name"] for t in json.loads((HERE / "agent" / "tools.json").read_text())]
        src = "".join(p.read_text() for p in (HERE / "agent").glob("*.cs"))
        missing = [n for n in names if f'"{n}"' not in src]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
