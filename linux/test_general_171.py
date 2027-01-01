# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Driver 1.7.1: short fuzzy words are exact after folding; pause_while holds a job's input during a cutscene."""
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import live_feed as live
import server


class ShortFuzzy(unittest.TestCase):
    def test_short_words_need_every_letter(self):
        rule = {"contains": "LOSE", "match_mode": "fuzzy"}
        noise = 'aS = norSE a a S 71 | a nor,SE "2, == S 7]'          # noisy OCR text must not falsely match a short target word
        self.assertFalse(live.text_has(rule, noise))
        self.assertTrue(live.text_has(rule, "YOU L0SE"))
        self.assertTrue(live.text_has({"contains": "WIN", "match_mode": "fuzzy"}, "W1N"))
        self.assertFalse(live.text_has({"contains": "WIN", "match_mode": "fuzzy"}, "Fighter"))
        self.assertTrue(live.text_has({"contains": "Jordan", "match_mode": "fuzzy"}, "Fighter Jordon"))


class PauseWhile(unittest.TestCase):
    def setUp(self):
        self.scope = "pause-unit-test"
        self.feed = live.Feed("epoch:1", None, 10000)
        self.state = {"id": "epoch:1", "focused": True, "visible": True,
                      "rect": [0, 0, 64, 48], "screen": [640, 480], "monitors": 1}
        self.feed.update_window(self.state)
        server.LIVE.by_scope[self.scope] = self.feed

    def tearDown(self):
        server.LIVE.close(self.scope)

    def test_rule_shape_is_checked(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        args = {"feed": self.feed.id, "actions": [{"key": "j"}], "stop": {"name": "s", "kind": "still"},
                "max_duration_ms": 1000, "max_repeats": 1,
                "pause_while": {"name": "hud", "kind": "visual_change", "region": [0, 0, 8, 8]}}
        with self.assertRaisesRegex(ValueError, "compare:'baseline'"):
            server.job_request(self.feed, "start_reflex", args)
        self.assertIn("pause_while", server.TOOLS["start_reflex"]["inputSchema"]["properties"])

    def test_no_input_while_the_region_differs_then_it_resumes(self):
        completion = live.Watch([{"name": "end", "kind": "timeout"}])
        completion.rules = []
        stop = live.Watch([{"name": "end", "kind": "still"}])
        pause = live.Watch([{"name": "hud", "kind": "visual_change", "compare": "baseline", "region": [0, 0, 8, 8]}])
        pause.state["hud"] = {"active": True}                         # the HUD is missing when the job starts
        job = {"id": "job", "cancel": threading.Event(), "condition": ("stop", stop), "pause": ("pause", pause),
               "reflex": True, "actions": [{"key": "j"}], "held": ["a"], "interval_ms": 30, "revision": 0,
               "started_ms": live.now(), "deadline": live.now() + 3000, "progress": {}}
        self.feed.job = job
        self.feed.watches.update(stop=stop, pause=pause)
        desk = MagicMock()
        desk.session = MagicMock()
        desk.keysym.side_effect = lambda key: ord(key[0])
        desk.target.return_value = {**self.state, "focused_id": self.feed.window}
        pressed_while_paused = []

        def keep_fresh_then_restore():
            end = time.monotonic() + .25
            while time.monotonic() < end:
                self.feed.publish(Image.new("RGB", (64, 48)), live.now())
                pressed_while_paused.append(desk.session.NotifyKeyboardKeysym.call_count)
                time.sleep(.02)
            pause.state["hud"]["active"] = False                      # the HUD is back
            for _ in range(20):
                self.feed.publish(Image.new("RGB", (64, 48)), live.now())
                time.sleep(.02)

        helper = threading.Thread(target=keep_fresh_then_restore)
        helper.start()
        args = {"actions": [{"key": "j"}], "stop": stop.rules[0], "max_repeats": 1,
                "pause_while": pause.rules[0]}
        with patch.object(server, "Desktop", return_value=desk), patch.object(server.ARCHIVE, "enqueue"):
            server.run_live_job(self.feed, job, completion, args, True, live.now() + 3000)
        helper.join()
        change = completion.events[0][0]["change"]
        self.assertEqual(set(pressed_while_paused), {0})              # nothing was pressed during the pause
        self.assertEqual((change["reason"], change["actions_dispatched"]), ("max_repeats", 1))
        self.assertGreaterEqual(change["paused_ms"], 200)
        self.assertNotIn("pause", self.feed.watches)                  # its watch is released with the job


class FunctionKeys(unittest.TestCase):
    def test_f_keys_are_the_x11_keysyms(self):
        # F1 is 0xFFBE. Until 1.7.2 the table was one too high: "F1" sent F2 and "F3" sent F4.
        self.assertEqual(server.KEYS["f1"], 0xFFBE)
        self.assertEqual(server.KEYS["f3"], 0xFFC0)
        self.assertEqual(server.KEYS["f12"], 0xFFC9)

    def test_punctuation_key_names_resolve_to_x11_keysyms(self):
        desk = server.Desktop()
        for name, expected in (("minus", 0x002D), ("hyphen", 0x002D), ("plus", 0x002B),
                               ("equal", 0x003D), ("equals", 0x003D), ("underscore", 0x005F),
                               ("comma", 0x002C), ("period", 0x002E), ("slash", 0x002F),
                               ("bracketleft", 0x005B), ("bracketright", 0x005D)):
            self.assertEqual(desk.keysym(name), expected)


if __name__ == "__main__":
    unittest.main()
