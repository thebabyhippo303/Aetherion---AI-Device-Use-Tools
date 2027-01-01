# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Driver 1.6: baseline comparison, per-rule measurements, image-space regions, key gaps, relative pointer."""
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import live_feed as live
import server


def frame(seq, stamp, shade, gen=1):
    return live.Frame(seq, gen, stamp, Image.new("RGB", (64, 48), shade))


class General16(unittest.TestCase):
    def test_fade_fires_on_baseline_but_not_frame_to_frame(self):
        shades = [(v, v, v) for v in range(0, 130, 6)]          # about 2 % per frame, 50 % in all
        prev = live.Watch([{"name": "cut", "kind": "visual_change", "threshold": .2}])
        base = live.Watch([{"name": "fade", "kind": "visual_change", "threshold": .2, "compare": "baseline"}])
        hits = {"cut": 0, "fade": 0}
        for i, shade in enumerate(shades):
            for watch in (prev, base):
                for rule, change, _ in watch.evaluate(frame(i + 1, i * 16, shade), {}):
                    hits[rule["name"]] += 1
                    self.assertEqual(change["compare"], rule.get("compare", "previous"))
        self.assertEqual(hits, {"cut": 0, "fade": 1})
        state = {r["rule"]: r for w in (prev, base) for r in w.rule_state()}
        self.assertLess(state["cut"]["peak_delta"], .2)          # the timeout diagnostics show why it never fired
        self.assertGreaterEqual(state["fade"]["peak_delta"], .2)

    def test_compare_is_validated(self):
        with self.assertRaisesRegex(ValueError, "compare"):
            live.Watch([{"name": "a", "kind": "visual_change", "compare": "first"}])
        with self.assertRaisesRegex(ValueError, "visual_change rules only"):
            live.Watch([{"name": "a", "kind": "still", "compare": "baseline"}])

    def test_text_rule_reports_what_ocr_read(self):
        watch = live.Watch([{"name": "gone", "kind": "text", "contains": "Wait", "transition": "disappears",
                             "region": [0, 0, 64, 48]}])
        with patch.object(live, "ocr", side_effect=["Pleose Woit", "menu"]), patch.object(live, "now") as clock:
            clock.return_value = 1000
            list(watch.evaluate(frame(1, 0, "black"), {}, True))
            clock.return_value = 2000
            events = list(watch.evaluate(frame(2, 500, "white"), {}, True))
        self.assertEqual(events, [])                              # OCR never read the word, so nothing could disappear
        row = watch.rule_state()[0]
        self.assertEqual((row["text_at_registration"], row["text_latest"]), ("Pleose Woit", "menu"))
        self.assertIs(row["contains_at_registration"], False)

    def test_registration_warns_when_the_cue_is_not_readable(self):
        feed = MagicMock()
        feed.stop.is_set.return_value = False
        watch = live.Watch([{"name": "gone", "kind": "text", "contains": "Wait", "transition": "disappears",
                             "region": [0, 0, 64, 48]}])
        with patch.object(live, "ocr", return_value="Pleose Woit"):
            list(watch.evaluate(frame(1, 0, "black"), {}, True))
        report = server.watch_report(feed, watch)
        self.assertIn("cannot be seen", report["warnings"][0])
        self.assertIn("compare:'baseline'", report["warnings"][0])

    def test_region_read_off_a_returned_image_is_converted(self):
        # latest_frame returned region [0, 340, 1660, 1420] as a 960 x 625 picture
        rule = server.feed_rule({"name": "combat", "kind": "text", "contains": "Combat", "region": [790, 35, 905, 60],
                                 "region_space": {"region": [0, 340, 1660, 1420], "image_size": [960, 625]}})
        self.assertNotIn("region_space", rule)
        left, top, right, bottom = rule["region"]
        self.assertTrue(1360 <= left <= 1368 and 398 <= top <= 402 and 1563 <= right <= 1567 and 442 <= bottom <= 446)
        with self.assertRaisesRegex(ValueError, "outside the 960x625 image"):
            server.feed_rule({"name": "x", "kind": "text", "region": [0, 0, 961, 10],
                              "region_space": {"region": [0, 340, 1660, 1420], "image_size": [960, 625]}})
        args = {"stop": {"name": "a", "kind": "still"}, "steps": [{"expect": {"name": "b", "kind": "text",
                "region": [0, 0, 96, 62], "region_space": {"region": [0, 0, 1920, 1250], "image_size": [960, 625]}}}]}
        server.feed_rules(args)
        self.assertEqual(args["steps"][0]["expect"]["region"], [0, 0, 192, 124])

    def test_key_gap_limits_say_what_to_do(self):
        desk = server.Desktop()
        with self.assertRaisesRegex(ValueError, "use hold_key"):
            desk.press_keys(["a"], hold_ms=600)
        with self.assertRaisesRegex(ValueError, "at most 2000"):
            desk.press_keys(["a"], gap_ms=2500)
        self.assertEqual(server.TOOLS["press_keys"]["inputSchema"]["properties"]["gap_ms"]["maximum"], 2000)

    def test_nudge_sends_relative_motion_then_clicks_in_place(self):
        desk = server.Desktop()
        desk.session = MagicMock()
        with patch.object(desk, "ensure"), patch.object(desk, "ydo") as ydo, patch.object(server.time, "sleep"):
            out = desk.nudge(-300, 40, button="left", steps=3)
        calls = desk.session.NotifyPointerMotionRelative.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertAlmostEqual(sum(float(c.args[0]) for c in calls), -300)
        ydo.assert_called_once_with("click", "0xC0")
        self.assertEqual((out["clicks_sent"], out["delivery"]), (1, "dispatched"))
        desk.session.NotifyPointerMotionAbsolute.assert_not_called()
        with self.assertRaisesRegex(ValueError, "dx must be"):
            desk.nudge(9000, 0)
        self.assertIn("nudge_pointer", server.TOOLS)


if __name__ == "__main__":
    unittest.main()
