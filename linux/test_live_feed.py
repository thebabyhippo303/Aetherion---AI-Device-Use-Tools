# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import contextlib
import io
import json
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import live_feed as live
import server


def frame(seq, stamp, shade, gen=1):
    return live.Frame(seq, gen, stamp, Image.new("RGB", (64, 48), shade))


class Rules(unittest.TestCase):
    def test_bench_timer_monotonic_and_scoped(self):
        with patch.dict(server.TIMERS, clear=True), patch.object(live, "now") as clock:
            clock.return_value = 1000
            start = server.benchmark_timer("a", "start", duration_ms=600)
            self.assertEqual(start["deadline_ms"] - start["started_at_ms"], 600)
            self.assertEqual(server.benchmark_timer("b", "status")["status"], "not_found")
            with self.assertRaisesRegex(ValueError, "already running"):
                server.benchmark_timer("a", "start")
            clock.return_value = 1610
            self.assertEqual(server.benchmark_timer("a", "status")["status"], "expired")
            self.assertEqual(server.benchmark_timer("a", "stop")["elapsed_ms"], 610)
            clock.return_value = 9000
            self.assertEqual(server.benchmark_timer("a", "status")["elapsed_ms"], 610)

    def test_raw_ring_overwrites_and_reuses_fixed_slots(self):
        ring = live.RawRing(3)
        storage = ring.slots
        for frame_id in range(10):
            ring.append(frame_id)
        self.assertIs(ring.slots, storage)
        self.assertEqual(tuple(ring), (7, 8, 9))
        self.assertEqual(ring[-1], 9)
        ring.clear()
        self.assertEqual(ring.slots, [None, None, None])

    def test_still_requires_motion_and_fresh_frames(self):
        watch = live.Watch([{"name": "rest", "kind": "still", "still_ms": 100}])
        for seq in range(4):
            self.assertEqual(list(watch.evaluate(frame(seq, seq * 40, "black"), {})), [])
        for seq in range(4, 8):
            self.assertEqual(list(watch.evaluate(frame(seq, seq * 40, "white"), {})), [])
        self.assertEqual(list(watch.evaluate(frame(8, 600, "white"), {})), [])
        for seq in range(9, 13):
            self.assertEqual(list(watch.evaluate(frame(seq, 600 + (seq - 8) * 35, "black"), {})), [])
        self.assertEqual(len(list(watch.evaluate(frame(13, 780, "black"), {}))), 1)

    def test_event_edges_and_named_popup_gate(self):
        popup = {"id": "p", "title": "Save"}
        watch = live.Watch([{"name": "popup", "kind": "dialog"},
                            {"name": "image", "kind": "visual_change", "when_dialog": "save"}])
        watch.prime(frame(1, 0, "black"), {})
        events = list(watch.evaluate(frame(2, 1, "black"), {"p": popup}))
        self.assertEqual(events[0][1], {"opened": [popup], "closed": []})
        self.assertEqual(list(watch.evaluate(frame(3, 2, "white"), {"p": popup}))[0][0]["name"], "image")
        self.assertFalse(list(watch.evaluate(frame(4, 3, "black"), {"p": popup})))

    def test_text_reports_before_after(self):
        watch = live.Watch([{"name": "done", "kind": "text", "contains": "done",
                            "region": [0, 0, 64, 48]}])
        with patch.object(live, "ocr", side_effect=["Waiting", "Done"]), \
                patch.object(live, "now", side_effect=[1000, 1000, 1000, 1300, 1300, 1300]):
            self.assertFalse(list(watch.evaluate(frame(1, 0, "black"), {}, True)))
            events = list(watch.evaluate(frame(2, 300, "white"), {}, True))
        self.assertEqual(events[0][1], {"before": "Waiting", "after": "Done", "source": "ocr"})
        self.assertEqual(watch.ocr_attempts, 2)
        self.assertEqual(watch.ocr_errors, 0)

    def test_whole_word_text_rule_does_not_match_larger_name(self):
        watch = live.Watch([{"name": "result", "kind": "text", "contains": "WIN",
                             "match_mode": "whole_word", "region": [0, 0, 64, 48]}])
        clock = [1000]
        with patch.object(live, "ocr", side_effect=["Waiting", "Wing Zero", "WIN"]), \
                patch.object(live, "now", side_effect=lambda: clock[0]):
            self.assertFalse(list(watch.evaluate(frame(1, 0, "black"), {}, True)))
            clock[0] += 300
            self.assertFalse(list(watch.evaluate(frame(2, 300, "white"), {}, True)))
            clock[0] += 300
            event = list(watch.evaluate(frame(3, 600, "black"), {}, True))
        self.assertEqual(event[0][1]["after"], "WIN")


class FeedTools(unittest.TestCase):
    def setUp(self):
        self.scope = "feed-unit-test"
        self.feed = live.Feed("epoch:1", None, 10000)
        self.state = {"id": "epoch:1", "focused": True, "visible": True,
                      "rect": [0, 0, 64, 48], "screen": [640, 480], "monitors": 1}
        self.feed.update_window(self.state)
        server.LIVE.by_scope[self.scope] = self.feed
        self.args = {"feed": self.feed.id}

    def tearDown(self):
        server.LIVE.close(self.scope)

    def read(self, **args):
        result = server.live_request("latest_frame", {**self.args, **args}, self.scope)
        return json.loads(result["content"][0]["text"]), result["content"][1:]

    def test_latest_only_images_and_access_scope(self):
        for n in range(25):
            self.feed.publish(Image.new("RGB", (64, 48), n), live.now())
        metadata, images = self.read(region=[0, 0, 16, 12])
        self.assertEqual(metadata["seq"], 25)
        self.assertEqual(metadata["image_size"], [16, 12])
        self.assertEqual(images[0]["mimeType"], "image/jpeg")
        metadata, images = self.read(return_image=False)
        self.assertFalse(images)
        self.assertEqual(metadata["seq"], 25)
        with self.assertRaises(ValueError):
            server.live_request("latest_frame", self.args, "other")

    def test_stale_frame_and_guard(self):
        image = Image.new("RGB", (64, 48))
        self.feed.publish(image, live.now() - 700)
        metadata, images = self.read()
        self.assertEqual(metadata["status"], "stale")
        self.assertFalse(images)
        guard = {**self.args, "seq": 1, "generation": 1}
        with self.assertRaises(server.StaleLiveFrame):
            server.guard_input(self.scope, guard, self.state)
        self.feed.publish(image, live.now())
        guard["seq"] = 2
        server.guard_input(self.scope, guard, self.state)
        with self.assertRaises(server.StaleLiveFrame):
            server.guard_input(self.scope, guard, {**self.state, "rect": [1, 0, 64, 48]})
        self.read(region=[0, 0, 20, 20])
        self.feed.publish(Image.new("RGB", (64, 48), "white"), live.now())
        with self.assertRaisesRegex(server.StaleLiveFrame, "observed region changed"):
            server.guard_input(self.scope, {**guard, "require_region_stable": True}, self.state)

    def test_guard_never_falls_through_to_desktop(self):
        with patch.object(server.DESKTOP, "press_keys") as dispatch:
            result = server.call_tool("press_keys", {"keys": ["a"], "live_guard": {
                **self.args, "seq": 1, "generation": 1}}, self.scope)
        dispatch.assert_not_called()
        self.assertEqual(result["stop_reason"], "stale")

    def test_expired_absolute_deadline_starts_no_job(self):
        args = {**self.args, "actions": [{"key": "j"}],
                "stop": {"name": "end", "kind": "timeout"},
                "max_duration_ms": 1000, "max_repeats": 2,
                "deadline_ms": int(time.time() * 1000) - 1}
        with patch("server.threading.Thread") as worker:
            result = server.job_request(self.feed, "start_reflex", args)
        worker.assert_not_called()
        self.assertEqual(result, {"status": "deadline", "reason": "absolute deadline already expired",
                                  "actions_dispatched": 0})
        self.assertIsNone(self.feed.job)

    def test_reflex_registers_all_outcomes_on_one_watch(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        rules = [{"name": "lose", "kind": "text", "contains": "LOSE", "region": [0, 0, 64, 48]},
                 {"name": "win", "kind": "text", "contains": "WIN", "region": [0, 0, 64, 48]}]
        args = {**self.args, "actions": [{"key": "j"}], "stop": rules[0],
                "stop_any": rules[1:], "max_duration_ms": 1000, "max_repeats": 2}
        with patch("server.threading.Thread"):
            result = server.job_request(self.feed, "start_reflex", args)
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.feed.job["condition"][1].rules, rules)

    def test_reflex_focus_loss_is_explicit_and_sends_no_key(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        watch = live.Watch([{"name": "end", "kind": "timeout"}])
        watch.rules = []
        stop = live.Watch([{"name": "end", "kind": "timeout"}])
        job = {"id": "job", "cancel": __import__("threading").Event(), "condition": ("stop", stop)}
        self.feed.job = job
        self.feed.watches["stop"] = stop
        desk = MagicMock()
        desk.session = None
        desk.target.side_effect = RuntimeError("Attached window is not focused and visible; no input sent")
        args = {"actions": [{"key": "j"}], "stop": stop.rules[0], "max_repeats": 1}
        with patch.object(server, "Desktop", return_value=desk), patch.object(server.ARCHIVE, "enqueue"):
            server.run_live_job(self.feed, job, watch, args, True, live.now() + 1000)
        event = watch.events[0][0]["change"]
        self.assertEqual(event["reason"], "focus_lost")
        self.assertEqual(event["actions_dispatched"], 0)
        desk.ensure.assert_not_called()

    def test_secondary_stop_latched_before_dispatch_stops_without_input(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        completion = live.Watch([{"name": "end", "kind": "timeout"}])
        completion.rules = []
        rules = [{"name": "loss", "kind": "text", "contains": "LOSE", "region": [0, 0, 64, 48]},
                 {"name": "win", "kind": "text", "contains": "WIN", "region": [0, 0, 64, 48]}]
        stop = live.Watch(rules)
        stop.events.append(({"rule": "win", "kind": "text", "change": {"after": "WIN"}}, None))
        job = {"id": "job", "cancel": __import__("threading").Event(), "condition": ("stop", stop)}
        self.feed.job = job
        self.feed.watches["stop"] = stop
        desk = MagicMock()
        desk.session = None
        desk.target.return_value = {**self.state, "focused_id": self.feed.window}
        args = {"actions": [{"key": "j"}], "stop": rules[0], "stop_any": rules[1:],
                "max_repeats": 1}
        with patch.object(server, "Desktop", return_value=desk), patch.object(server.ARCHIVE, "enqueue"):
            server.run_live_job(self.feed, job, completion, args, True, live.now() + 1000)
        event = completion.events[0][0]["change"]
        self.assertEqual(event["reason"], "condition_matched")
        self.assertEqual(event["matched"]["rule"], "win")
        self.assertEqual(event["actions_dispatched"], 0)
        desk.ensure.assert_not_called()

    def test_deadline_crossed_before_action_dispatch(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        completion = live.Watch([{"name": "end", "kind": "timeout"}])
        completion.rules = []
        stop = live.Watch([{"name": "end", "kind": "timeout"}])
        job = {"id": "job", "cancel": __import__("threading").Event(), "condition": ("stop", stop)}
        self.feed.job = job
        self.feed.watches["stop"] = stop
        desk = MagicMock()
        desk.session = None
        args = {"actions": [{"key": "j"}], "stop": stop.rules[0], "max_repeats": 1,
                "deadline_ms": int(time.time() * 1000) - 1}
        with patch.object(server, "Desktop", return_value=desk), patch.object(server.ARCHIVE, "enqueue"):
            server.run_live_job(self.feed, job, completion, args, True, live.now() + 1000)
        event = completion.events[0][0]["change"]
        self.assertEqual(event["reason"], "deadline")
        self.assertEqual(event["actions_dispatched"], 0)
        desk.target.assert_not_called()

    def test_burst_keeps_order_collapses_identical_and_uses_native_crop(self):
        img = Image.new("RGB", (64, 48), "black")
        history = [(1, 1, 100, img), (2, 1, 250, img)]
        latest = frame(3, 400, "white")
        info, image = live.burst(history, latest, region=[0, 0, 32, 24],
                                 interval_ms=100, mode="auto", diff=True)
        self.assertEqual(info["view"], "burst")
        self.assertEqual(info["collapsed_frames"], 1)
        self.assertEqual([t["seq"] for t in info["tiles"]], [2, 3])
        self.assertGreater(len(image[0]), 0)

    def test_burst_legible_lifts_dim_tiles_only_when_requested(self):
        dim = Image.new("RGB", (64, 48), (40, 40, 40))
        history = [(1, 1, 100, dim)]
        latest = frame(2, 400, (60, 60, 60))
        _, plain = live.burst(history, latest, region=[0, 0, 64, 48], interval_ms=100,
                              mode="burst")
        _, lifted = live.burst(history, latest, region=[0, 0, 64, 48], interval_ms=100,
                               mode="burst", enhance="legible")
        plain_img = Image.open(io.BytesIO(plain[0])).convert("L")
        lifted_img = Image.open(io.BytesIO(lifted[0])).convert("L")
        self.assertGreater(sum(lifted_img.tobytes()), sum(plain_img.tobytes()))
        with self.assertRaisesRegex(ValueError, "enhance"):
            live.burst(history, latest, region=[0, 0, 64, 48], enhance="bright")

    def test_capture_refusal_names_the_actual_reason(self):
        obj = MagicMock()
        obj.scale.return_value = 1.0
        base = {"rect": [10, 10, 100, 100], "popups": [], "screen": [200, 200],
                "monitors": 1, "covered": False}
        with self.assertRaisesRegex(RuntimeError, "another window covers it"):
            server.Desktop.surface_geometry(obj, {**base, "covered": True})
        with self.assertRaisesRegex(RuntimeError, r"rect \[150, 10, 100, 100\] exceeds screen \[200, 200\]"):
            server.Desktop.surface_geometry(obj, {**base, "rect": [150, 10, 100, 100]})
        with self.assertRaisesRegex(RuntimeError, "spans 2 monitors"):
            server.Desktop.surface_geometry(obj, {**base, "monitors": 2})

    def test_wait_does_not_block_other_requests_and_close_wakes_it(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        watch = server.live_request("watch", {**self.args, "rules": [
            {"name": "motion", "kind": "visual_change"}]}, self.scope)
        ident = json.loads(watch["content"][0]["text"])["watch"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            server.start_live_wait(123, {**self.args, "watch": ident, "timeout_ms": 2000}, self.scope)
            self.assertEqual(self.read(return_image=False)[0]["seq"], 1)
            server.live_request("close_feed", self.args, self.scope)
            until = time.monotonic() + 1
            while not output.getvalue() and time.monotonic() < until:
                time.sleep(.005)
        self.assertEqual(json.loads(json.loads(output.getvalue())["result"]["content"][0]["text"])["status"],
                         "closed")

    def test_wait_merges_pending_events_without_extra_turn(self):
        self.feed.publish(Image.new("RGB", (64, 48)), live.now())
        watch = server.live_request("watch", {**self.args, "rules": [
            {"name": "one", "kind": "timeout"}, {"name": "two", "kind": "timeout"}]}, self.scope)
        ident = json.loads(watch["content"][0]["text"])["watch"]
        with self.feed.cv:
            for name in ("one", "two"):
                self.feed.watches[ident].events.append(({
                    "rule": name, "kind": "timeout", "change": {}, "detected_ms": live.now()}, None))
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(server, "promote_frame", return_value=None):
            server.start_live_wait(124, {**self.args, "watch": ident, "return_image": False}, self.scope)
            until = time.monotonic() + 1
            while not output.getvalue() and time.monotonic() < until:
                time.sleep(.005)
        result = json.loads(json.loads(output.getvalue())["result"]["content"][0]["text"])
        self.assertEqual([event["rule"] for event in result["events"]], ["one", "two"])
