# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Linux inline clip summaries and local staging, without live desktop input."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import server
import screen_cache
from clip_relay import stage_reply


MP4 = b"\x00\x00\x00\x18ftypmp42\x00test"


class ClipRelayTests(unittest.TestCase):
    def test_linux_encoder_opt_in_and_nested_summary(self):
        feed = Mock(generation=2, history=[])
        feed.frame.generation = 2
        feed.stop.is_set.return_value = False
        feed.metadata.return_value = {"status": "ok", "window_region_hint": [0, 0, 4, 4]}
        remote = Path("/remote/computer-use/clip-aetherioncu42.mp4")
        with patch.object(server.live, "video_clip", return_value=({"video_bytes": len(MP4)}, MP4)), \
                patch.object(server, "store_screenshot", return_value=remote), \
                patch.object(feed, "cv"):
            with patch.dict(server.os.environ, {"AETHERION_CU_INLINE_CLIP": "0"}):
                self.assertNotIn("_clip_b64", server.feed_clip(feed, {}))
            with patch.dict(server.os.environ, {"AETHERION_CU_INLINE_CLIP": "1"}):
                direct = server.feed_clip(feed, {})
                summary = server.clip_summary(feed, {})
                self.assertEqual(direct["_clip_b64"], summary["_clip_b64"])
                self.assertEqual(base64.b64decode(summary["_clip_b64"]), MP4)
        with tempfile.TemporaryDirectory() as temp, patch.object(screen_cache, "ROOT", Path(temp)):
            payload = {"clip": summary}
            msg = {"jsonrpc": "2.0", "id": 7, "result": {
                "content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}}
            raw = stage_reply(json.dumps(msg).encode())
            self.assertNotIn(b"_clip_b64", raw)
            result = json.loads(raw)["result"]
            staged = json.loads(result["content"][0]["text"])
            self.assertEqual(staged, result["structuredContent"])
            self.assertEqual(staged["clip"]["remote_clip_path"], str(remote))
            path = Path(staged["clip"]["clip_path"])
            self.assertEqual(path.parent, Path(temp) / "computer-use")
            self.assertEqual(path.read_bytes(), MP4)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_corrupt_or_unwritable_clip_does_not_leak_bytes_or_claim_a_local_path(self):
        for encoded, failure in [("bad!", None), (base64.b64encode(MP4).decode(), OSError("disk full"))]:
            with self.subTest(encoded=encoded), patch.object(screen_cache, "store", side_effect=failure):
                payload = {"clip_path": "/remote/file.mp4", "_clip_b64": encoded}
                msg = {"id": 1, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
                raw = stage_reply(json.dumps(msg).encode())
                clip = json.loads(json.loads(raw)["result"]["content"][0]["text"])
                self.assertNotIn("_clip_b64", clip)
                self.assertNotIn("clip_path", clip)
                self.assertEqual(clip["remote_clip_path"], "/remote/file.mp4")
                self.assertIn("could not stage", clip["clip_stage_error"])

    def test_reply_without_inline_clip_passes_unchanged(self):
        raw = b'{"id":1,"result":{"content":[{"type":"text","text":"{\\"clip_path\\":\\"/local/file.mp4\\"}"}]}}\n'
        self.assertIs(stage_reply(raw), raw)
