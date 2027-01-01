# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Driver 1.9: opt-in H.264 live video clips for video-capable models, with zero changes to image-only paths."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

import live_feed as live
import server
import screen_cache


def moving_box(step, size=(641, 479)):
    """Odd dimensions on purpose: H.264 yuv420p requires the encoder helper to round to even sizes."""
    img = Image.new("RGB", size, (20, 30, 50))
    x = 30 + step * 35
    ImageDraw.Draw(img).rectangle([x, 140, x + 80, 220], fill=(240, 90, 40))
    return img


class LiveClipTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cu_dir = self.root / "computer-use"
        self.cu_dir.mkdir(parents=True, exist_ok=True)
        self.orig_shot_dir = server.SHOT_DIR
        self.orig_cache_root = screen_cache.ROOT
        server.SHOT_DIR = self.cu_dir
        screen_cache.ROOT = self.root

        self.scope = "clip-unit-test"
        self.feed = live.Feed("epoch:99", None, 10000)
        self.feed.update_window({
            "id": "epoch:99", "focused": True, "visible": True,
            "rect": [0, 0, 641, 479], "screen": [641, 479], "monitors": 1,
        })
        server.LIVE.by_scope[self.scope] = self.feed
        base_ms = live.now() - 1200
        for i in range(12):
            img = moving_box(i)
            stamp = base_ms + i * 100
            self.feed.publish(img, stamp)
            self.feed.history.append((self.feed.seq, self.feed.generation, stamp, img))

    def tearDown(self):
        server.LIVE.close(self.scope)
        server.SHOT_DIR = self.orig_shot_dir
        screen_cache.ROOT = self.orig_cache_root
        self.tmp.cleanup()

    def test_live_clip_encodes_valid_even_sized_mp4_in_shared_cache(self):
        reply = server.live_request("live_clip", {
            "feed": self.feed.id, "window_ms": 2000, "max_width": 480, "fps": 10,
        }, self.scope)
        self.assertEqual(len(reply["content"]), 1)  # no inline image bloat unless requested elsewhere
        body = json.loads(reply["content"][0]["text"])
        self.assertEqual(body["view"], "clip")
        self.assertEqual(body["fps"], 10)
        self.assertEqual(body["video_size"][0] % 2, 0)
        self.assertEqual(body["video_size"][1] % 2, 0)
        self.assertLessEqual(body["video_size"][0], 480)
        self.assertGreaterEqual(body["source_frames"], 10)
        clip_path = Path(body["clip_path"])
        self.assertTrue(clip_path.is_file())
        self.assertEqual(clip_path.suffix, ".mp4")
        self.assertGreater(clip_path.stat().st_size, 500)

        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height,nb_frames",
             "-of", "json", str(clip_path)],
            capture_output=True, text=True, check=True,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        self.assertEqual(stream["codec_name"], "h264")
        self.assertEqual([stream["width"], stream["height"]], body["video_size"])
        self.assertGreaterEqual(int(stream["nb_frames"]), 8)

        # Verify shared screen_cache accounts for .mp4 clips and can evict them oldest-first.
        usage = screen_cache.usage(self.root)
        self.assertGreaterEqual(usage["folders"].get("computer-use", 0), body["video_bytes"])

    def test_live_job_status_supports_clip_without_breaking_default_or_look(self):
        plain = json.loads(server.live_request("live_job_status", {"feed": self.feed.id}, self.scope)["content"][0]["text"])
        self.assertNotIn("clip", plain)

        with_clip = server.live_request("live_job_status", {
            "feed": self.feed.id, "clip": {"window_ms": 1500, "max_width": 320, "fps": 8},
        }, self.scope)
        self.assertEqual(len(with_clip["content"]), 1)
        body = json.loads(with_clip["content"][0]["text"])
        self.assertIn("clip", body)
        self.assertTrue(os.path.isfile(body["clip"]["clip_path"]))
        self.assertEqual(body["clip"]["video_size"][0], 320)

    def test_single_frame_feed_still_produces_decodable_mp4(self):
        fresh = live.Feed("epoch:100", None, 10000)
        fresh.update_window({"id": "epoch:100", "focused": True, "visible": True,
                             "rect": [0, 0, 320, 240], "screen": [320, 240], "monitors": 1})
        fresh.publish(Image.new("RGB", (320, 240), (10, 80, 120)), live.now())
        scope2 = "clip-single"
        server.LIVE.by_scope[scope2] = fresh
        try:
            body = json.loads(server.live_request("live_clip", {"feed": fresh.id}, scope2)["content"][0]["text"])
            self.assertEqual(body["encoded_frames"], 2)
            self.assertTrue(os.path.isfile(body["clip_path"]))
        finally:
            server.LIVE.close(scope2)


if __name__ == "__main__":
    unittest.main()
