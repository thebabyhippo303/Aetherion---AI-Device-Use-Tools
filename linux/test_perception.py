# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from perception import (candidate, change_regions, marks, merge, register_viewport,
                        visual_candidates)


class PixelPerception(unittest.TestCase):
    def test_unlabeled_detector(self):
        image = Image.new("RGB", (450, 240), "#222222")
        ImageDraw.Draw(image).rounded_rectangle((74, 56, 183, 107), 5, fill="#cccccc")
        found = visual_candidates(image, (0, 0, *image.size))
        self.assertTrue(any(e["clickable"] and not e["label"] and
                            abs(e["box"][0]-74) < 5 for e in found), found)

    def test_fusion_overlay_and_identity(self):
        box = [20, 50, 110, 86]
        items = [candidate(box, "dom", "button", "Open", .97, True),
                 candidate(box, "atspi", "push button", "Open", .90, True),
                 candidate([18, 48, 111, 88], "visual", "button candidate", "", .56, True),
                 candidate([44, 61, 72, 76], "ocr", "text", "Open", .64)]
        merged, next_id = merge(items)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["sources"], ["atspi", "dom", "ocr", "visual"])
        self.assertEqual(merge(items, merged, next_id)[0][0]["id"], merged[0]["id"])
        image = Image.new("RGB", (160, 100))
        self.assertNotEqual(marks(image, merged).tobytes(), image.tobytes())

    def test_local_changes(self):
        before = Image.new("RGB", (320, 240), "white")
        after = before.copy()
        ImageDraw.Draw(after).rectangle((145, 90, 165, 115), fill="black")
        self.assertEqual(change_regions(before, before), [])
        self.assertEqual(change_regions(before, after), [[128, 64, 192, 128]])

    def test_viewport_registration(self):
        image = Image.fromarray(np.random.default_rng(42).integers(0, 256, (600, 850, 3), dtype=np.uint8))
        viewport = image.crop((21, 83, 805, 567))
        self.assertEqual(register_viewport(image, viewport), (21, 83))
        self.assertIsNone(register_viewport(image, Image.new("RGB", (784, 484))))


if __name__ == "__main__":
    unittest.main(verbosity=2)
