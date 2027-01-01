# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Driver 1.8: the local tracking loop, cheaper looks, look-with-update, one-call wait."""
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

import live_feed as live
import server
import tracker


def road(center, width=200, size=(640, 480), colour=(90, 90, 95)):
    """Green ground with a grey road whose centre is at `center` (0-1) across the picture."""
    image = Image.new("RGB", size, (30, 120, 40))
    x = int(center * size[0])
    ImageDraw.Draw(image).rectangle([x - width // 2, 0, x + width // 2, size[1]], fill=colour)
    return image


SPEC = {"region": [0, 200, 640, 300], "sample": [300, 400, 340, 440], "left_key": "Left", "right_key": "Right"}


class Measure(unittest.TestCase):
    def test_centre_left_and_right(self):
        for center, key in ((0.5, None), (0.3, "Left"), (0.75, "Right")):
            image = road(center)
            ImageDraw.Draw(image).rectangle([300, 400, 340, 440], fill=(90, 90, 95))   # the sample sits on road colour
            reading, _ = tracker.measure(image, SPEC)
            self.assertAlmostEqual(reading["position"], center, delta=0.03)
            side, duty, ease = tracker.decide(reading, SPEC)
            self.assertEqual(side, key)
            self.assertEqual(duty > 0, key is not None)

    def test_duty_grows_with_error_and_ease_trips(self):
        spec = {**SPEC, "ease_keys": ["z"], "ease_above": 0.2, "gain": 3.0}
        small = tracker.decide({"error": 0.1}, spec)
        large = tracker.decide({"error": 0.3}, spec)
        self.assertLess(small[1], large[1])
        self.assertEqual((small[2], large[2]), (False, True))
        self.assertEqual(tracker.decide({"error": None}, spec), (None, 0.0, True))     # nothing to follow: lift off

    def test_no_match_gives_no_position(self):
        image = Image.new("RGB", (640, 480), (30, 120, 40))
        ImageDraw.Draw(image).rectangle([300, 400, 340, 440], fill=(200, 0, 0))
        reading, _ = tracker.measure(image, SPEC)
        self.assertIsNone(reading["position"])

    def test_lighting_change_is_followed_by_the_sample(self):
        image = road(0.65, colour=(150, 100, 40))                                       # an orange-lit tunnel
        ImageDraw.Draw(image).rectangle([300, 400, 340, 440], fill=(150, 100, 40))
        reading, _ = tracker.measure(image, SPEC)
        self.assertAlmostEqual(reading["position"], 0.65, delta=0.03)

    def test_validation(self):
        with self.assertRaisesRegex(ValueError, "track.region"):
            tracker.validate({**SPEC, "region": [0, 0, 9999, 10]}, 640, 480)
        with self.assertRaisesRegex(ValueError, "one key name"):
            tracker.validate({**SPEC, "left_key": "a+b"}, 640, 480)
        with self.assertRaisesRegex(ValueError, "period_ms"):
            tracker.validate({**SPEC, "period_ms": 5}, 640, 480)


class Edges(unittest.TestCase):
    def tunnel(self, lo, hi):
        """Road and walls the same colour, divided only by two thin bright lines."""
        image = Image.new("RGB", (640, 480), (120, 80, 30))
        draw = ImageDraw.Draw(image)
        for x in (lo, hi):
            draw.rectangle([x - 4, 0, x + 4, 480], fill=(230, 200, 90))
        return image

    def test_colour_is_blind_but_edges_find_the_lane(self):
        image = self.tunnel(260, 560)                                   # lane centre at 410 / 640 = 0.64
        spec = {**SPEC, "sample": [380, 240, 420, 260]}
        blind, _ = tracker.measure(image, spec)
        self.assertIsNone(blind["position"])                            # everything matched: blind, not centred
        self.assertGreater(blind["coverage"], 0.92)
        self.assertEqual(tracker.decide(blind, spec), (None, 0.0, True))
        reading, _ = tracker.measure(image, {**spec, "measure": "edges"})
        self.assertAlmostEqual(reading["position"], 0.64, delta=0.03)
        self.assertEqual(tracker.decide(reading, {**spec, "measure": "edges"})[0], "Right")

    def test_edges_with_no_line_in_sight_is_blind(self):
        image = Image.new("RGB", (640, 480), (120, 80, 30))
        reading, _ = tracker.measure(image, {**SPEC, "measure": "edges"})
        self.assertIsNone(reading["position"])

    def test_frozen_band(self):
        a = road(0.5)
        sig, same = tracker.frozen(None, a, SPEC)
        self.assertFalse(same)
        self.assertTrue(tracker.frozen(sig, a, SPEC)[1])
        self.assertFalse(tracker.frozen(sig, road(0.8), SPEC)[1])

    def test_stuck_validation(self):
        with self.assertRaisesRegex(ValueError, "stuck needs keys"):
            tracker.validate({**SPEC, "stuck": {}}, 640, 480)
        with self.assertRaisesRegex(ValueError, "measure"):
            tracker.validate({**SPEC, "measure": "magic"}, 640, 480)

class Loop(unittest.TestCase):
    def setUp(self):
        self.scope = "tracker-unit-test"
        self.feed = live.Feed("epoch:1", None, 10000)
        self.state = {"id": "epoch:1", "focused": True, "visible": True,
                      "rect": [0, 0, 640, 480], "screen": [640, 480], "monitors": 1}
        self.feed.update_window(self.state)
        server.LIVE.by_scope[self.scope] = self.feed

    def tearDown(self):
        server.LIVE.close(self.scope)

    def frames(self, center, seconds):
        image = road(center)
        ImageDraw.Draw(image).rectangle([300, 400, 340, 440], fill=(90, 90, 95))
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.feed.publish(image, live.now())
            time.sleep(.015)

    def run_job(self, center, held=("z",), extra=None, seconds=.5):
        self.feed.publish(road(0.5), live.now())
        desk = MagicMock()
        desk.session = MagicMock()
        desk.keysym.side_effect = lambda name: sum(name.encode())
        desk.target.return_value = {**self.state, "focused_id": self.feed.window}
        with patch.object(server, "Desktop", return_value=desk), \
                patch.object(server.DESKTOP, "keysym", side_effect=lambda name: sum(name.encode())):
            out = server.job_request(self.feed, "start_tracker", {
                "feed": self.feed.id, "track": {**SPEC, **(extra or {})}, "held": list(held), "max_duration_ms": 5000})
            self.frames(center, seconds)
            status = server.job_request(self.feed, "live_job_status", {"feed": self.feed.id})
            server.job_request(self.feed, "cancel_live_job", {"feed": self.feed.id, "job": out["job"]})
            for _ in range(100):
                if self.feed.job is None:
                    break
                time.sleep(.01)
        done = self.feed.watches[out["watch"]].events[0][0]["change"]
        calls = [(c.args[0], c.args[1]) for c in desk.session.NotifyKeyboardKeysym.call_args_list]
        return status, done, calls

    def test_steers_toward_the_road_and_keeps_the_pedal_down(self):
        status, done, calls = self.run_job(0.75)
        code = lambda name: sum(name.encode())
        self.assertEqual(status["kind"], "tracker")
        self.assertEqual(status["reading"]["key"], "Right")
        self.assertGreater(done["right_ms"], 0)
        self.assertEqual(done["left_ms"], 0)
        self.assertIn((code("z"), True), calls)
        self.assertNotIn((code("Left"), True), calls)
        presses = [k for k, down in calls if down]
        releases = [k for k, down in calls if not down]
        self.assertEqual(sorted(set(presses)), sorted(set(releases)))        # everything pressed was released
        self.assertEqual(done["reason"], "cancelled")
        self.assertGreater(done["iterations"], 5)

    def test_centred_road_sends_no_steering(self):
        status, done, calls = self.run_job(0.5)
        self.assertEqual((done["left_ms"], done["right_ms"]), (0, 0))

    def test_ease_releases_the_pedal_in_a_sharp_error(self):
        status, done, calls = self.run_job(0.85, extra={"ease_keys": ["z"], "ease_above": 0.2})
        self.assertTrue(status["reading"]["eased"])
        self.assertGreater(done["eased_ms"], 0)

    def test_frozen_picture_triggers_the_recovery_keys(self):
        status, done, calls = self.run_job(0.5, extra={"stuck": {"keys": ["j", "Right"], "still_ms": 300, "hold_ms": 150}},
                                           seconds=1.0)
        code = lambda name: sum(name.encode())
        self.assertGreaterEqual(done["recoveries"], 1)
        self.assertIn((code("j"), True), calls)
        self.assertIn((code("j"), False), calls)

    def test_a_steering_key_in_held_stays_down(self):
        status, done, calls = self.run_job(0.5, held=("z", "Right"))
        code = lambda name: sum(name.encode())
        index = calls.index((code("Right"), True))
        self.assertNotIn((code("Right"), False), calls[index:-3])        # only released when the job ends

    def test_update_changes_the_rule_while_running(self):
        self.feed.publish(road(0.5), live.now())
        self.feed.job = {"id": "j", "reflex": False, "track": tracker.validate(dict(SPEC), 640, 480), "held": ["z"],
                         "revision": 0, "progress": {}, "started_ms": live.now(), "deadline": live.now() + 1000}
        with patch.object(server.DESKTOP, "keysym", return_value=1):
            out = server.job_request(self.feed, "update_live_job", {"feed": self.feed.id, "job": "j",
                                                                 "track": {"gain": 6.0, "target": 0.4}, "held": []})
        self.assertEqual((out["track"]["gain"], out["track"]["target"], out["held"]), (6.0, 0.4, []))
        self.assertEqual(out["track"]["left_key"], "Left")                    # untouched fields are kept
        self.feed.job = None


class Looks(unittest.TestCase):
    def setUp(self):
        self.scope = "look-unit-test"
        self.feed = live.Feed("epoch:1", None, 10000)
        self.feed.update_window({"id": "epoch:1", "focused": True, "visible": True,
                                 "rect": [0, 0, 640, 480], "screen": [640, 480], "monitors": 1})
        server.LIVE.by_scope[self.scope] = self.feed
        self.feed.publish(road(0.5, size=(1280, 960)), live.now())

    def tearDown(self):
        server.LIVE.close(self.scope)

    def test_small_look_is_smaller(self):
        big = server.live_request("latest_frame", {"feed": self.feed.id}, self.scope)
        small = server.live_request("latest_frame", {"feed": self.feed.id, "max_width": 320}, self.scope)
        size = lambda r: json.loads(r["content"][0]["text"])["image_size"]
        self.assertEqual(size(small)[0], 320)
        self.assertGreater(size(big)[0], 320)
        self.assertLess(len(small["content"][1]["data"]), len(big["content"][1]["data"]))

    def test_status_can_carry_a_look(self):
        out = server.live_request("live_job_status", {"feed": self.feed.id, "look": {"max_width": 200}}, self.scope)
        body = json.loads(out["content"][0]["text"])
        self.assertEqual(body["status"], "not_running")
        self.assertEqual(body["image_size"][0], 200)
        self.assertEqual(len(out["content"]), 2)

    def test_probe_reports_without_input(self):
        out = server.live_request("track_probe", {"feed": self.feed.id, "track": {
            "region": [0, 400, 1280, 600], "sample": [620, 800, 660, 840]}}, self.scope)
        body = json.loads(out["content"][0]["text"])
        self.assertAlmostEqual(body["position"], 0.5, delta=0.03)
        self.assertIsNone(body["would_press"])
        self.assertEqual(len(out["content"]), 2)

    def test_tools_are_listed(self):
        for name in ("track_probe", "start_tracker", "wait_for"):
            self.assertIn(name, server.TOOLS)
            self.assertIn(name, server.LIVE_TOOLS)


if __name__ == "__main__":
    unittest.main()
