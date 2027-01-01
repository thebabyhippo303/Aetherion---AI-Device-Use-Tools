# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from frame_archive import Archive
from server import SHOT_LIMIT_BYTES, store_screenshot


class FrameArchive(unittest.TestCase):
    def test_production_quotas_roll_over_independently(self):
        # Sparse fixtures exercise the actual production byte limits without
        # allocating nearly 10 GB on the desktop's tmpfs.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = Archive(root / "archive")
            image = Image.new("RGB", (16, 16), "blue")
            quotas = {"stills": SHOT_LIMIT_BYTES, **archive.quotas}
            for category in archive.quotas:
                archive.save("mismatch" if category == "job" else category,
                             f"old-{category}", image, {})
            still = root / "desktop-aetherioncu1.webp"
            with still.open("wb") as file:
                file.truncate(quotas["stills"])
            with sqlite3.connect(archive.root / "frames.sqlite3") as db:
                for category in archive.quotas:
                    path = archive.root / category / f"old-{category}.webp"
                    with path.open("r+b") as file:
                        file.truncate(quotas[category])
                    db.execute("UPDATE frames SET bytes=? WHERE path=?", (quotas[category], str(path)))
            # One shared 10 GB ring across desktop and device drivers (common/screen_cache.py).
            self.assertEqual(quotas["stills"], 10_000_000_000)
            self.assertLessEqual(sum(archive.quotas.values()), quotas["stills"])
            store_screenshot(root, "desktop-aetherioncu2.webp", b"new still")
            self.assertFalse(still.exists())
            self.assertTrue((archive.root / "wake/old-wake.webp").exists())
            self.assertTrue((archive.root / "job/old-job.webp").exists())
            archive.save("wake", "new-wake", image, {})
            self.assertFalse((archive.root / "wake/old-wake.webp").exists())
            self.assertTrue((archive.root / "job/old-job.webp").exists())
            archive.save("mismatch", "new-job", image, {})
            self.assertFalse((archive.root / "job/old-job.webp").exists())
            self.assertTrue((archive.root / "wake/new-wake.webp").exists())
            with sqlite3.connect(archive.root / "frames.sqlite3") as db:
                self.assertEqual(set(db.execute("SELECT id FROM frames")), {("new-wake",), ("new-job",)})

    def test_rollover_keeps_quota_and_index_in_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = Archive(root, quotas={"wake": 430, "job": 430})
            for index in range(12):
                for kind in ("wake", "mismatch"):
                    archive.save(kind, f"sample-{kind}-{index}", Image.new("RGB", (64, 48), (index, 30, 40)),
                                 {"window_id": "fixture", "frame_seq": index})
            with sqlite3.connect(root / "frames.sqlite3") as db:
                for category in ("wake", "job"):
                    paths = list((root / category).glob("*.webp"))
                    rows = list(db.execute("SELECT path,bytes,metadata FROM frames WHERE category=?", (category,)))
                    self.assertEqual({str(p) for p in paths}, {row[0] for row in rows})
                    self.assertLessEqual(sum(p.stat().st_size for p in paths), 430)
                    self.assertIn('"frame_seq": 11', "".join(r[2] for r in rows))
                    with Image.open(paths[-1]) as image:
                        self.assertEqual(image.format, "WEBP")

    def test_backpressure_sheds_index_before_mismatch(self):
        archive = Archive(Path("/unused"), queue_limit=2)
        image = Image.new("RGB", (8, 8))
        with patch("frame_archive.threading.Thread"):
            archive.enqueue("still_index", None, {"path": "/unused"})
            archive.enqueue("wake", image, {})
            archive.enqueue("mismatch", image, {})
            self.assertEqual(archive.enqueue("still_index", None, {})["status"], "dropped")
        self.assertEqual(archive.stats()["dropped"], {"still_index": 2})
        self.assertEqual({x[0] for x in archive.pending}, {"wake", "mismatch"})

    def test_still_ring_does_not_evict_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = Archive(root / "archive", quotas={"wake": 500, "job": 500})
            archive.save("mismatch", "only", Image.new("RGB", (16, 16)), {"job_id": "drill"})
            for index in range(5):
                path = store_screenshot(root, f"desktop-aetherioncu{index}.webp", b"fixture" * 3, limit=45)
                archive.save("still_index", f"still-{index}", None, {"path": str(path)})
            self.assertEqual(len(list(root.glob("desktop-aetherioncu*.webp"))), 2)
            self.assertTrue((root / "archive/job/only.webp").is_file())
            with sqlite3.connect(root / "archive/frames.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM frames").fetchone(), (3,))
