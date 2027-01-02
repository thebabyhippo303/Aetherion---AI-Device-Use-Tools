# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import importlib.util, os, shlex, tempfile, unittest
from pathlib import Path
from unittest import mock
from PIL import Image
spec = importlib.util.spec_from_file_location("du", Path(__file__).with_name("server.py")); du = importlib.util.module_from_spec(spec); spec.loader.exec_module(du)

FRONT = "  mResumedActivity: ActivityRecord{1a2b u0 com.example.app/.MainActivity t12}"

class T(unittest.TestCase):
    def test_pad_names(self):
        self.assertEqual(du.keyname("a"), ("gamepad", "BUTTON_A"))
        self.assertEqual(du.keyname("UP"), ("gamepad", "DPAD_UP"))
        self.assertEqual(du.keyname("home"), ("keyboard", "HOME"))
        self.assertEqual(du.keyname("KEYCODE_BUTTON_X"), ("gamepad", "BUTTON_X"))
        with self.assertRaises(ValueError): du.keyname("a; reboot")
    def test_coordinates_follow_the_last_picture(self):
        du.STATE.update(serial="t", scale={"t": 0.5}, size={"t": (1920, 1080)})
        self.assertEqual(du.dev_xy(100, 50), (200, 100))
        with self.assertRaises(ValueError): du.dev_xy(2000, 50)
    def test_after_input_reports_picture_dimensions(self):
        im = Image.new("RGB", (1600, 900), "black")
        with mock.patch.object(du, "shot", return_value=im):
            res, got = du.after_input({"settle_ms": 0}, None, {"action": "tap"})
        self.assertEqual((res["width"], res["height"]), (1600, 900))
        self.assertIs(got, im)
    def test_changed(self):
        a = Image.new("RGB", (40, 40), "black"); b = Image.new("RGB", (40, 40), "white")
        self.assertFalse(du.changed(a, a.copy())); self.assertTrue(du.changed(a, b)); self.assertIsNone(du.changed(None, a))
    def test_every_tool_has_a_schema(self):
        for n, s in du.TOOLS.items(): self.assertEqual(s["inputSchema"]["type"], "object", n)
    def test_text_the_screen_reader_cannot_read_fails_at_once(self):
        du.OCR_LANGS = {"eng", "osd"}
        with self.assertRaises(ValueError): du.ocr_can_read("\u6c7a\u5b9a")
        with self.assertRaises(ValueError): du.call_tool("wait_for", {"text": "\u6b21\u3078", "timeout_ms": 60000})   # no device is touched
        du.ocr_can_read("PRESS START")
        du.OCR_LANGS = {"eng", "osd", "jpn"}; du.ocr_can_read("\u6c7a\u5b9a"); du.OCR_LANGS = None
    def test_type_text_refuses_non_ascii(self):
        du.STATE["serial"] = "t"
        with self.assertRaises(ValueError): du.call_tool("type_text", {"text": "café"})
    def test_open_app_refuses_a_bad_package(self):
        with self.assertRaises(ValueError): du.call_tool("open_app", {"package": "x; rm"})
    def test_open_app_requires_a_package(self):
        with mock.patch.object(du, "sh") as sh:
            with self.assertRaises(ValueError): du.call_tool("open_app", {})
        sh.assert_not_called()
        self.assertEqual(du.TOOLS["open_app"]["inputSchema"]["required"], ["package"])
    def test_open_app_uses_am_start_to_preserve_rotation_lock(self):
        du.STATE["serial"] = "t"
        seen = []
        def fake_sh(cmd, check=False):
            seen.append(cmd)
            if "resolve-activity" in cmd:
                return "com.example.app/.MainActivity"
            return "Starting: Intent { cmp=com.example.app/.MainActivity }"
        with mock.patch.object(du, "sh", side_effect=fake_sh), mock.patch.object(du, "after_input", return_value=({"opened": "com.example.app"}, None)):
            res, _ = du.call_tool("open_app", {"package": "com.example.app"})
        self.assertEqual(res["opened"], "com.example.app")
        self.assertTrue(any("am start -n com.example.app/.MainActivity" in c for c in seen))
        self.assertFalse(any("monkey " in c for c in seen))
        # Fallback path saves & restores accelerometer_rotation + user_rotation around monkey
        seen.clear()
        def fake_sh_fallback(cmd, check=False):
            seen.append(cmd)
            if "resolve-activity" in cmd: return "No activity found"
            if "get system accelerometer_rotation" in cmd: return "0"
            if "get system user_rotation" in cmd: return "1"
            return "Events injected: 1"
        with mock.patch.object(du, "sh", side_effect=fake_sh_fallback), mock.patch.object(du, "after_input", return_value=({"opened": "com.example.app"}, None)):
            du.call_tool("open_app", {"package": "com.example.app"})
        self.assertIn("settings put system accelerometer_rotation 0", seen)
        self.assertIn("settings put system user_rotation 1", seen)
    def test_app_log_reads_logcat_or_a_named_file(self):
        du.STATE["serial"] = "t"
        seen = []
        def fake_sh(cmd, check=False):
            seen.append(cmd)
            if cmd.startswith("stat "): return "2030-01-02 03:04:05.000000"
            return "app started\napi token abc\nkey=123\nsee https://example.com\nframe drawn"
        with mock.patch.object(du, "sh", side_effect=fake_sh):
            res, _ = du.call_tool("app_log", {"lines": 20})
            self.assertEqual(res, {"source": "logcat", "text": "app started\nframe drawn"})
            self.assertEqual(seen, ["logcat -d -t 20"])
            seen.clear()
            du.call_tool("app_log", {"grep": "frame", "lines": 900})
            self.assertEqual(seen, ["logcat -d | grep -n -i -E -e frame | tail -400"])
            seen.clear()
            path = "/sdcard/Android/data/com.example.app/files/app.log"
            res, _ = du.call_tool("app_log", {"file": path, "lines": 10})
            self.assertEqual((res["source"], res["file"], res["modified"]), ("file", path, "2030-01-02 03:04:05"))
            self.assertEqual(seen[0], f"tail -10 {path}")
            seen.clear()
            odd, pat = "/sdcard/a b; reboot.log", "$(reboot) 'x'"
            du.call_tool("app_log", {"file": odd, "grep": pat})
            self.assertEqual(shlex.split(seen[0])[:9], ["grep", "-n", "-i", "-E", "-e", pat, odd, "|", "tail"])
            seen.clear()
            for bad in ("app.log", "x; rm", "/sdcard/a\nreboot"):
                with self.assertRaises(ValueError, msg=bad): du.call_tool("app_log", {"file": bad})
            self.assertEqual(seen, [])
        self.assertIn("file", du.TOOLS["app_log"]["inputSchema"]["properties"])
    def test_device_info_reports_the_app_in_front(self):
        du.STATE["serial"] = "t"
        front, seen = [FRONT], []
        def fake_sh(cmd, check=False):
            seen.append(cmd)
            if cmd.startswith("dumpsys activity"): return front[0]
            if cmd.startswith("dumpsys package com.example.app "): return "    versionCode=7 minSdk=28\n    versionName=1.2"
            if cmd.startswith("ps -A"): return "u0_a1 123 com.example.app:game"
            return ""
        with mock.patch.object(du, "sh", side_effect=fake_sh):
            res, _ = du.call_tool("device_info", {})
            self.assertEqual(res["app"], {"package": "com.example.app", "versionCode": "7", "versionName": "1.2"})
            self.assertEqual(res["foreground"]["package"], "com.example.app")
            self.assertTrue(res["game_running"])
            front[0] = ""; seen.clear()
            res, _ = du.call_tool("device_info", {})
            self.assertEqual(res["app"], {"package": None, "versionCode": None, "versionName": None})
            self.assertFalse(res["game_running"])
            self.assertFalse(any(c.startswith(("dumpsys package", "ps -A")) for c in seen))
    def test_install_apk_reports_one_app_before_and_after(self):
        du.STATE["serial"] = "t"
        fronts = iter([{"package": "com.example.app", "activity": ".MainActivity"}] * 2 + [{"package": "com.example.home", "activity": ".Home"}] * 2)
        with tempfile.TemporaryDirectory() as d:
            apk = Path(d) / "app.apk"; apk.write_bytes(b"PK")
            with mock.patch.object(du, "sh", return_value=""), mock.patch.object(du, "adb", return_value="Success\n") as adb, mock.patch.object(du, "foreground", side_effect=lambda: next(fronts)):
                res, _ = du.call_tool("install_apk", {"path": str(apk)})
        self.assertEqual((res["result"], res["before"]["package"], res["after"]["package"]), ("Success", "com.example.app", "com.example.app"))
        self.assertEqual(adb.call_args.args[:2], ("install", "-r"))
    def test_adb_is_looked_for_in_order(self):
        home = os.path.join(str(Path.home() / "Android/Sdk"), "platform-tools", "adb")
        order = ["/chosen/adb", "/sdkroot/platform-tools/adb", "/androidhome/platform-tools/adb", home, "/onpath/adb"]
        env = {"AETHERION_ADB": order[0], "ANDROID_SDK_ROOT": "/sdkroot", "ANDROID_HOME": "/androidhome"}
        present = set(order)
        with mock.patch.dict(os.environ, env), mock.patch.object(du.shutil, "which", return_value=order[-1]), mock.patch.object(du.os.path, "exists", side_effect=lambda p: p in present):
            for want in order:
                self.assertEqual(du.adb_path(), want)
                present.remove(want)
            with self.assertRaises(ValueError): du.adb_path()
    def test_wait_for_missing_text_respects_ms_deadline(self):
        import time
        blank = Image.new("RGB", (40, 40), "black")
        du.OCR_LANGS = {"eng", "osd"}
        try:
            t0 = time.monotonic()
            with mock.patch.object(du, "shot", return_value=blank), mock.patch.object(du, "find_text", return_value=[]):
                res, im = du.call_tool("wait_for", {"text": "NEVER_PRESENT", "timeout_ms": 150})
            elapsed = time.monotonic() - t0
        finally:
            du.OCR_LANGS = None
        self.assertEqual(res, {"found": False, "changed": False, "timed_out": True})
        self.assertIs(im, blank)
        self.assertLess(elapsed, 2.0)
    def test_pads_commands_checked_before_sending(self):
        import hid_pads as h
        self.assertEqual(h.check("press START 0.2", 3), ([1, 2, 3], "press START 0.2"))
        self.assertEqual(h.check("P2 down lb", 3), ([2], "down L"))
        self.assertEqual(h.check("stick 200 50", 2), ([1, 2], "stick 200 50"))
        for bad in ("press A 9", "press A x", "press A 0.001", "P4 press A", "press Q", "down A 0.2", "stick 300 1", "jump A"):
            with self.assertRaises(ValueError, msg=bad): h.check(bad, 3)
    def test_pads_report_and_bad_line(self):
        import hid_pads as h
        class B:
            dir = tempfile.mkdtemp(prefix="hidpads-test-"); sent = []
            def send(self, o): self.sent.append(o["report"])
        b = B(); p = h.Pad(1, b)
        p.btn = {"A", "START", "RIGHT", "UP"}; p.report()
        self.assertEqual(b.sent[-1], [1, 8, 1, 128, 128])   # A bit 0, START bit 11, hat up-right = 1
        p.q.put("press A 99"); p.q.put("down X"); p.q.put(None); p.thread.join(2)
        self.assertEqual(b.sent[-1][0] & 8, 8)              # the worker lived on after the bad line
        self.assertIn("error press A 99", open(b.dir + "/pad1.log").read())
    def test_pads_multipads_sync_barrier(self):
        import hid_pads as h, threading, time
        events = []
        ev_lock = threading.Lock()
        class FakeBank(h.Bank):
            def __init__(self):
                super().__init__(adb_cmd=["adb"])
                self.dir = tempfile.mkdtemp(prefix="hidpads-sync-")
                self.log = open(self.dir + "/skill_calls.log", "a", encoding="utf-8")
                self.count = 4
            def running(self): return True
            def send(self, o):
                with ev_lock:
                    events.append((time.monotonic(), o["id"], o["report"][1] & 8))   # START = bit 11 (byte 1 bit 3)
        b = FakeBank()
        b.pads = {k: h.Pad(k, b) for k in range(1, 5)}
        try:
            # Skew P1 with a 120ms prior hold, then send an all-pad START press: P1..P4 must still hit START down & up together.
            b.press(["P1 press A 0.12", "press START 0.10"])
            for p in b.pads.values(): p.q.put(None)
            for p in b.pads.values(): p.thread.join(3)
        finally:
            b.log.close()
            for p in b.pads.values(): p.log.close()
        downs = {k: t for t, k, s in events if s}
        ups = {}
        for t, k, s in events:
            if not s and k in downs and t >= downs[k] and k not in ups:
                ups[k] = t
        self.assertEqual(set(downs.keys()), {1, 2, 3, 4})
        self.assertEqual(set(ups.keys()), {1, 2, 3, 4})
        self.assertLess(max(downs.values()) - min(downs.values()), 0.04)
        self.assertLess(max(ups.values()) - min(ups.values()), 0.04)
if __name__ == "__main__": unittest.main()
