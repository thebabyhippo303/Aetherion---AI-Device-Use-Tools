# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Driver 1.7: fuzzy text, stronger OCR passes, long steerable jobs with held keys, self-freeing job watches."""
import threading
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import live_feed as live
import server


def frame(seq, stamp, shade, gen=1):
    return live.Frame(seq, gen, stamp, Image.new("RGB", (64, 48), shade))


class Fuzzy(unittest.TestCase):
    def test_misread_names_match_and_unrelated_text_does_not(self):
        self.assertGreaterEqual(live.fuzzy_ratio("Jordan", "Fighter Jordon"), .9)     # the miss from the Xeen run
        self.assertGreaterEqual(live.fuzzy_ratio("Please Wait", "Pleose Woit..."), .9)
        self.assertGreaterEqual(live.fuzzy_ratio("WIN", "W1N"), 1.0)
        self.assertLess(live.fuzzy_ratio("Combat", "The Party Found:"), .72)
        self.assertLess(live.fuzzy_ratio("LOSE", "WIN"), .72)
        self.assertEqual(live.fuzzy_ratio("WIN", ""), 0.0)

    def test_fuzzy_rule_fires_where_substring_did_not(self):
        base = {"name": "ghost", "kind": "text", "contains": "Jordan", "region": [0, 0, 64, 48]}
        for mode, expected in (("substring", 0), ("fuzzy", 1)):
            watch = live.Watch([{**base, "match_mode": mode}])
            with patch.object(live, "ocr", side_effect=["a - i Leech |", "Fighter Jordon"]), \
                    patch.object(live, "now") as clock:
                clock.return_value = 1000
                list(watch.evaluate(frame(1, 0, "black"), {}, True))
                clock.return_value = 2000
                events = list(watch.evaluate(frame(2, 500, "white"), {}, True))
            self.assertEqual(len(events), expected, mode)
        self.assertEqual(watch.rule_state()[0]["ratio_latest"], 1.0)

    def test_fuzzy_validation(self):
        with self.assertRaisesRegex(ValueError, "at least 3"):
            live.Watch([{"name": "a", "kind": "text", "contains": "ok", "match_mode": "fuzzy", "region": [0, 0, 8, 8]}])
        with self.assertRaisesRegex(ValueError, "min_ratio"):
            live.Watch([{"name": "a", "kind": "text", "contains": "okay", "match_mode": "fuzzy", "min_ratio": .2,
                         "region": [0, 0, 8, 8]}])


class OcrPasses(unittest.TestCase):
    def test_small_dark_one_line_crop_gets_enlarged_inverted_and_single_line_reads(self):
        seen = []
        def fake(picture, psm):
            seen.append((picture.size, psm, picture.getpixel((0, 0)) > 128))
            return {11: "W1N", 7: "WIN"}[psm] if not seen[-1][2] else "WIN"
        with patch.object(live, "_tesseract", side_effect=fake):
            text = live.ocr(Image.new("RGB", (200, 40), (10, 10, 10)))
        self.assertEqual([s[1] for s in seen], [11, 7, 7])
        self.assertEqual(seen[0][0], (600, 120))                 # enlarged three times
        self.assertTrue(seen[2][2])                               # third pass is the inverted picture
        self.assertEqual(text, "W1N | WIN")

    def test_error_only_when_every_pass_fails(self):
        with patch.object(live, "_tesseract", side_effect=OSError("no tesseract")):
            with self.assertRaises(OSError):
                live.ocr(Image.new("RGB", (400, 300), "white"))
        with patch.object(live, "_tesseract", side_effect=[OSError("x"), "READY"]):
            self.assertEqual(live.ocr(Image.new("RGB", (400, 60), "white")), "READY")


class Jobs(unittest.TestCase):
    def feed(self):
        feed = MagicMock()
        feed.cv = threading.Condition()
        feed.stop.is_set.return_value = False
        feed.frame = frame(1, 0, "black")
        feed.watches = {}
        feed.job = None
        feed.id = "f"
        return feed

    def test_limits_are_minutes_not_seconds(self):
        props = server.TOOLS["start_reflex"]["inputSchema"]["properties"]
        self.assertEqual(props["max_duration_ms"]["maximum"], 600000)
        self.assertEqual(props["max_repeats"]["maximum"], 100000)
        self.assertEqual(props["actions"]["items"]["properties"]["hold_ms"]["maximum"], 2000)
        self.assertIn("held", props)
        for name in ("update_live_job", "live_job_status"):
            self.assertIn(name, server.TOOLS)
            self.assertIn(name, server.LIVE_TOOLS)

    def test_update_and_status_of_a_running_reflex(self):
        feed = self.feed()
        feed.job = {"id": "j1", "reflex": True, "actions": [{"key": "j"}], "held": [], "interval_ms": 120,
                    "revision": 0, "started_ms": live.now(), "deadline": live.now() + 60000,
                    "progress": {"iterations": 3, "actions_dispatched": 9}}
        out = server.job_request(feed, "update_live_job", {"feed": "f", "job": "j1", "actions": [{"key": "a+k", "hold_ms": 900}],
                                                         "held": ["w"], "interval_ms": 200})
        self.assertEqual((out["status"], out["revision"], out["held"]), ("updated", 1, ["w"]))
        status = server.job_request(feed, "live_job_status", {"feed": "f"})
        self.assertEqual((status["iterations"], status["actions"], status["interval_ms"]),
                         (3, [{"key": "a+k", "hold_ms": 900}], 200))
        self.assertEqual(server.job_request(feed, "update_live_job", {"feed": "f", "job": "other"})["status"], "not_running")
        with self.assertRaisesRegex(ValueError, "one key name"):
            server.job_request(feed, "update_live_job", {"feed": "f", "job": "j1", "held": ["a+b"]})
        with self.assertRaisesRegex(ValueError, "unknown key"):
            server.job_request(feed, "update_live_job", {"feed": "f", "job": "j1", "actions": [{"key": "notakey"}]})
        feed.job["reflex"] = False
        with self.assertRaisesRegex(ValueError, "Only a reflex"):
            server.job_request(feed, "update_live_job", {"feed": "f", "job": "j1", "interval_ms": 100})
        feed.job = None
        self.assertEqual(server.job_request(feed, "live_job_status", {"feed": "f"})["status"], "not_running")

    def test_finished_job_watches_free_their_slots(self):
        feed = self.feed()
        def done(finished_ago, delivered=False, waiting=False):
            watch = live.Watch([{"name": "completion", "kind": "visual_change"}])
            watch.rules = []
            watch.job_finished_ms = live.now() - finished_ago
            watch.job_delivered = delivered
            watch.waiting = waiting
            return watch
        feed.watches = {"read": done(1000, delivered=True), "old": done(40000), "fresh": done(1000),
                        "waited": done(40000, waiting=True), "mine": live.Watch([{"name": "x", "kind": "still"}])}
        args = {"feed": "f", "actions": [{"key": "j"}], "stop": {"name": "s", "kind": "still"},
                "max_duration_ms": 1000, "max_repeats": 1}
        with patch.object(server, "register_feed_watch", return_value=("c", MagicMock())), \
                patch.object(server.threading, "Thread") as thread:
            out = server.job_request(feed, "start_reflex", args)
        self.assertEqual(out["status"], "running")
        thread.assert_called_once()
        self.assertEqual(sorted(k for k in feed.watches if k != out["watch"]), ["fresh", "mine", "waited"])

    def test_refusals_say_which_limit(self):
        feed = self.feed()
        args = {"feed": "f", "actions": [{"key": "j"}], "stop": {"name": "s", "kind": "still"},
                "max_duration_ms": 1000, "max_repeats": 1}
        feed.job = {"id": "busy"}
        with self.assertRaisesRegex(ValueError, "already running"):
            server.job_request(feed, "start_reflex", dict(args))
        feed.job = None
        feed.watches = {str(i): live.Watch([{"name": "x", "kind": "still"}]) for i in range(5)}
        with self.assertRaisesRegex(ValueError, "No free watch slot"):
            server.job_request(feed, "start_reflex", dict(args))


if __name__ == "__main__":
    unittest.main()
