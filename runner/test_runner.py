# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""The real runner, run as a program, against a local HTTP server that plays the model and against MCP server processes:
the Android driver of this repository (no device) and fake_driver.py. Nothing here sends input to a desktop or device."""
import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import media
from fake_driver import png
from mcp_client import Driver
from runner import function_tools

ANDROID = HERE.parent / "android" / "server.py"
KEY = "test-key-0123456789abcdef"


def call(name, arguments=None, ident="c1"):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments or {})}}


def use(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def answer(text="done"):
    return {"role": "assistant", "content": text}


class Model:
    """Plays a chat-completions endpoint. A reply is a message dict, a (status, body, headers) tuple, or "hang"."""

    def __init__(self, *replies):
        self.replies, self.requests, self.release = list(replies), [], threading.Event()
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                reply = model.replies.pop(0) if model.replies else (500, "no reply scripted", {})
                if reply == "hang":
                    model.release.wait(60)
                    return
                if isinstance(reply, dict):
                    reply = (200, json.dumps({"choices": [{"message": reply, "finish_reason": "stop"}]}), {})
                status, text, headers = reply
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(text.encode())))
                self.end_headers()
                self.wfile.write(text.encode())

            do_GET = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.env = {k: v for k, v in os.environ.items() if k not in ("AETHERION_API_KEY", "OPENAI_API_KEY")
                    and not k.lower().endswith("_proxy")}
        self.env.update(FAKE_DIR=str(self.folder), AETHERION_CACHE=str(self.folder / "cache"), no_proxy="*")

    def model(self, *replies):
        model = Model(*replies)
        self.addCleanup(model.close)
        return model

    def command(self, model, options=(), driver=None):
        return [sys.executable, "-B", str(HERE / "runner.py"), "--endpoint", model.url, "--model", "test-model",
                "--task", "do the thing", *options, "--", *(driver or [sys.executable, "-B", str(HERE / "fake_driver.py")])]

    def run_runner(self, model, options=(), driver=None, env=None):
        return subprocess.run(self.command(model, options, driver), env={**self.env, **(env or {})},
                              capture_output=True, text=True, timeout=90)

    def calls(self):
        path = self.folder / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def driver_pid(self):
        return int((self.folder / "pid").read_text())


def parts_of(body, kind):
    return [p for m in body["messages"] if isinstance(m["content"], list) for p in m["content"] if p["type"] == kind]


class RealDriver(Base):
    """The Android server of this repository as a real process."""

    def test_initialize_and_tools_list(self):
        driver = Driver([sys.executable, "-B", str(ANDROID)], self.env)
        self.addCleanup(driver.close)
        self.assertEqual(driver.start("test")["name"], "android-device-use")
        listed = driver.list_tools()
        tools = function_tools(listed, [], [])
        self.assertEqual(len(tools), len(listed))
        by_name = {t["function"]["name"]: t["function"] for t in tools}
        self.assertIn("device_screenshot", by_name)
        self.assertEqual(by_name["tap"]["parameters"]["required"], ["x", "y"])
        self.assertTrue(by_name["tap"]["description"])
        driver.close()
        self.assertIsNotNone(driver.process.poll())

    def test_loop_with_a_tool_that_sends_no_input(self):
        model = self.model(use(call("cache_usage")), answer("the cache is empty"))
        done = self.run_runner(model, ["--tools", "cache_usage"], [sys.executable, "-B", str(ANDROID)])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "the cache is empty\n")
        self.assertIn("driver android-device-use", done.stderr)
        first, second = (r["body"] for r in model.requests)
        self.assertEqual(model.requests[0]["path"], "/v1/chat/completions")
        self.assertEqual([t["function"]["name"] for t in first["tools"]], ["cache_usage"])
        self.assertEqual([m["role"] for m in second["messages"]], ["system", "user", "assistant", "tool"])
        self.assertIn("limit_bytes", second["messages"][-1]["content"])

    def test_list_tools_needs_no_endpoint(self):
        done = subprocess.run([sys.executable, "-B", str(HERE / "runner.py"), "--list-tools", "--exclude-tools", "pad*",
                               "--", sys.executable, "-B", str(ANDROID)], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        listed = done.stdout.split()
        self.assertIn("tap", listed)
        self.assertFalse([n for n in listed if n.startswith("pad")])


class Loop(Base):
    def test_pictures_follow_the_tool_messages_and_only_the_newest_stay(self):
        model = self.model(use(call("shot", ident="a"), call("shot", ident="b")), use(call("shot", ident="c")),
                           use(call("shot", ident="d")), answer())
        done = self.run_runner(model, ["--keep-images", "2", "--system", ""])
        self.assertEqual(done.returncode, 0, done.stderr)
        second = model.requests[1]["body"]["messages"]
        self.assertEqual([m["role"] for m in second], ["user", "assistant", "tool", "tool", "user"])
        self.assertEqual([m["tool_call_id"] for m in second[2:4]], ["a", "b"])
        for request in model.requests:
            for message in request["body"]["messages"]:
                if message["role"] == "tool":
                    self.assertIsInstance(message["content"], str)
                    self.assertNotIn("base64", message["content"])
        urls = [p["image_url"]["url"] for p in parts_of(model.requests[-1]["body"], "image_url")]
        self.assertEqual(urls, [media.data_uri("image/png", png(3)), media.data_uri("image/png", png(4))])
        notes = [p for p in parts_of(model.requests[-1]["body"], "text") if p["text"] == media.REMOVED]
        self.assertEqual(len(notes), 2)
        captions = [p["text"] for p in parts_of(model.requests[1]["body"], "text") if p["text"].startswith("Picture from ")]
        self.assertEqual(len(captions), 2)
        self.assertTrue(all("(1x1 pixels; coordinates 0..0, 0..0):" in c for c in captions), captions)
        self.assertEqual(media.image_size(png(1)), (1, 1))

    def test_video_is_sent_as_video_url_and_only_the_newest_clip_stays(self):
        (self.folder / "clip.mp4").write_bytes(b"file clip bytes")
        model = self.model(use(call("clip")), use(call("clip", {"inline": True, "nested": True}, "c2")), answer())
        done = self.run_runner(model, ["--video"])
        self.assertEqual(done.returncode, 0, done.stderr)
        first = parts_of(model.requests[1]["body"], "video_url")
        self.assertEqual([p["video_url"]["url"] for p in first], [media.data_uri("video/mp4", b"file clip bytes")])
        last = model.requests[2]["body"]
        self.assertEqual([p["video_url"]["url"] for p in parts_of(last, "video_url")],
                         [media.data_uri("video/mp4", b"inline clip bytes")])
        for message in last["messages"]:
            if message["role"] == "tool":
                self.assertNotIn("_clip_b64", message["content"])
                self.assertNotIn(base64.b64encode(b"inline clip bytes").decode(), message["content"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_without_video_a_clip_becomes_evenly_spaced_frames(self):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=2",
                        "-c:v", "mpeg4", str(self.folder / "clip.mp4")], check=True, capture_output=True, timeout=60)
        model = self.model(use(call("clip")), answer())
        done = self.run_runner(model, ["--clip-frames", "3"])
        self.assertEqual(done.returncode, 0, done.stderr)
        body = model.requests[1]["body"]
        stills = [p["image_url"]["url"] for p in parts_of(body, "image_url")]
        self.assertEqual(len(stills), 3)
        self.assertTrue(all(u.startswith("data:image/jpeg;base64,") for u in stills))
        self.assertEqual(len(set(stills)), 3)
        self.assertFalse(parts_of(body, "video_url"))
        video = (self.folder / "clip.mp4").read_bytes()
        every = media.frames(video, 1000)
        self.assertEqual(len(every), 20)
        self.assertEqual(media.frames(video, 3), [every[0], every[10], every[19]])

    def test_frames_never_outnumber_the_pictures_kept(self):
        seen = []
        original = media.frames
        self.addCleanup(setattr, media, "frames", original)
        media.frames = lambda data, count: seen.append(count) or [b"x"] * count
        result = {"content": [{"type": "text", "text": json.dumps({"clip_path": "a.mp4", "_clip_b64": "eA=="})}]}
        text, parts = media.convert(result, "clip", False, 2, 100)
        self.assertEqual(seen, [2])
        self.assertEqual(sum(p["type"] == "image_url" for p in parts), 2)
        self.assertNotIn("eA==", text)

    def test_a_clip_that_cannot_be_read_is_reported_to_the_model(self):
        secret = self.folder / "notes.txt"
        secret.write_text("not a clip")
        model = self.model(use(call("clip"), call("clip", {"path": str(secret)}, "c2")), answer())
        done = self.run_runner(model)
        self.assertEqual(done.returncode, 0, done.stderr)
        results = [m["content"] for m in model.requests[1]["body"]["messages"] if m["role"] == "tool"]
        self.assertIn("clip not attached: the clip file cannot be read", results[0])
        self.assertIn("not an .mp4 or .webm", results[1])
        self.assertEqual(model.requests[1]["body"]["messages"][-1]["role"], "tool")

    def test_only_offered_tools_run_and_bad_calls_are_answered(self):
        broken = {"id": "b", "type": "function", "function": {"name": "fail", "arguments": "{not json"}}
        bare = {"function": {"name": "fail", "arguments": {"k": 1}}, "extra_content": {"keep": "me"}}
        model = self.model(use(call("shot", ident="a"), broken, bare, call("long_text", ident="d")), answer())
        done = self.run_runner(model, ["--tools", "fail,long_*", "--max-text", "100"])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls(), [["fail", {"k": 1}], ["long_text", {}]])
        messages = model.requests[1]["body"]["messages"]
        results = [m["content"] for m in messages if m["role"] == "tool"]
        self.assertIn("no tool named 'shot'", results[0])
        self.assertIn("not a JSON object", results[1])
        self.assertEqual(results[2], "ERROR: it went wrong")
        self.assertTrue(results[3].endswith("[cut: 400 more characters]"), results[3])
        history = messages[2]["tool_calls"]
        self.assertEqual(history[1]["function"]["arguments"], "{}")
        self.assertEqual(history[2]["id"], "call_1_2")
        self.assertEqual(history[2]["extra_content"], {"keep": "me"})
        self.assertEqual(messages[5]["tool_call_id"], "call_1_2")

    def test_a_pattern_that_matches_nothing_is_an_error(self):
        model = self.model()
        done = self.run_runner(model, ["--exclude-tools", "shoot"])
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(model.requests, [])

    def test_step_limit_runs_nothing_from_the_last_reply(self):
        model = self.model(use(call("shot")), use(call("fail")), answer())
        done = self.run_runner(model, ["--max-steps", "2"])
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(done.stdout, "")
        self.assertEqual(len(model.requests), 2)
        self.assertEqual([c[0] for c in self.calls()], ["shot"])
        self.assertFalse(alive(self.driver_pid()))

    def test_extra_body_cannot_replace_the_runners_fields(self):
        model = self.model(answer())
        done = self.run_runner(model, ["--extra-body", '{"max_tokens": 7, "model": "other", "stream": true}'])
        self.assertEqual(done.returncode, 0, done.stderr)
        body = model.requests[0]["body"]
        self.assertEqual((body["max_tokens"], body["model"], body["stream"]), (7, "test-model", False))

    def test_a_busy_endpoint_is_tried_again(self):
        model = self.model((429, "slow down", {"Retry-After": "0"}), answer("second time"))
        done = self.run_runner(model)
        self.assertEqual((done.returncode, done.stdout), (0, "second time\n"), done.stderr)

    def test_a_driver_that_ends_is_an_error(self):
        model = self.model(use(call("exit")))
        done = self.run_runner(model)
        self.assertEqual(done.returncode, 1)
        self.assertIn("exit status 7", done.stderr)

    def test_held_pad_buttons_are_released_at_the_end(self):
        model = self.model(use(call("start_pad_job"), call("pads", {"action": "start"}, "c2")), answer())
        done = self.run_runner(model)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls()[2:], [["cancel_pad_job", {}], ["pad", {"release_all": True}], ["pads", {"action": "stop"}]])

    def test_no_release_calls_when_no_pad_was_used(self):
        model = self.model(use(call("shot")), answer())
        self.assertEqual(self.run_runner(model).returncode, 0)
        self.assertEqual(self.calls(), [["shot", {}]])


class Key(Base):
    def test_sent_to_the_endpoint_and_nowhere_else(self):
        model = self.model(use(call("shot")), answer(f"the key is {KEY}"))
        done = self.run_runner(model, env={"AETHERION_API_KEY": KEY})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(model.requests[0]["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, done.stdout + done.stderr)
        self.assertNotIn("AETHERION_API_KEY", json.loads((self.folder / "env.json").read_text()))
        self.assertNotIn(KEY, json.dumps([r["body"] for r in model.requests]))

    def test_another_variable_can_be_named(self):
        model = self.model(answer())
        done = self.run_runner(model, ["--api-key-env", "MY_KEY"], env={"MY_KEY": KEY})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(model.requests[0]["headers"]["Authorization"], "Bearer " + KEY)
        self.assertNotIn("MY_KEY", json.loads((self.folder / "env.json").read_text()))

    def test_no_key_no_header(self):
        model = self.model(answer())
        self.assertEqual(self.run_runner(model).returncode, 0)
        self.assertNotIn("Authorization", model.requests[0]["headers"])

    def test_redacted_when_the_endpoint_echoes_it(self):
        model = self.model((401, "x" * 990 + KEY, {}))
        done = self.run_runner(model, env={"AETHERION_API_KEY": KEY})
        self.assertEqual(done.returncode, 1)
        self.assertIn("HTTP 401", done.stderr)
        self.assertNotIn(KEY[:8], done.stderr)

    def test_not_carried_through_a_redirect(self):
        elsewhere = self.model(answer())
        model = self.model((302, "", {"Location": elsewhere.url}))
        done = self.run_runner(model, env={"AETHERION_API_KEY": KEY})
        self.assertEqual(done.returncode, 1)
        self.assertEqual(elsewhere.requests, [])

    def test_mistakes_with_a_key_do_not_print_it(self):
        model = self.model()
        for options, env in ((["--api-key", KEY], {}), (["--api-key=" + KEY], {}), (["--api-key-env", KEY], {}),
                             ([], {"AETHERION_API_KEY": KEY + "\nsecond"})):
            done = self.run_runner(model, options, env=env)
            self.assertEqual(done.returncode, 2, done.stderr)
            self.assertNotIn(KEY, done.stdout + done.stderr)
        self.assertEqual(model.requests, [])


@unittest.skipUnless(os.name == "posix", "POSIX signals")
class Stop(Base):
    def interrupted(self, model, ready, sig=signal.SIGINT, options=()):
        process = subprocess.Popen(self.command(model, options), env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        end = time.monotonic() + 30
        while not ready() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(ready(), "the runner never got that far")
        started = time.monotonic()
        os.killpg(process.pid, sig)   # as a terminal does: to the runner's whole group
        out, err = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 130, err)
        self.assertNotIn("Traceback (most recent call last):\n  File \"" + str(HERE / "runner.py"), err)
        self.assertFalse(alive(self.driver_pid()), "the driver is still running")
        return time.monotonic() - started

    def test_ctrl_c_while_the_model_is_thinking(self):
        model = self.model("hang")
        self.assertLess(self.interrupted(model, lambda: model.requests), 10)

    def test_ctrl_c_during_a_tool_call(self):
        model = self.model(use(call("slow")))
        self.assertLess(self.interrupted(model, (self.folder / "busy").exists), 10)

    def test_terminate_signal(self):
        model = self.model("hang")
        self.interrupted(model, lambda: model.requests, signal.SIGTERM)

    def test_a_driver_that_ignores_signals_is_killed(self):
        model = self.model(use(call("stubborn")))
        self.assertLess(self.interrupted(model, (self.folder / "busy").exists), 20)


if __name__ == "__main__":
    unittest.main()
