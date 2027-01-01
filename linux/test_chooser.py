# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class ChooserTests(unittest.TestCase):
    def test_files_must_be_nonempty_and_destinations_new(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.png"
            self.assertEqual(server.local_file(str(path), "save"), path)
            path.touch()
            with self.assertRaises(ValueError):
                server.local_file(str(path), "open")
            with self.assertRaises(ValueError):
                server.local_file(str(path), "save")
            path.write_bytes(b"x")
            self.assertEqual(server.local_file(str(path), "open"), path)
            with self.assertRaises(ValueError):
                server.local_file(str(Path(directory) / "bad\nname"), "save")

    def test_popup_outside_window_is_in_capture_but_empty_gap_is_not_clickable(self):
        desk = server.Desktop()
        desk.window_id = "root"
        state = {"rect": [10, 10, 100, 100], "screen": [400, 400], "covered": False,
                 "monitors": 1, "popups": [{"id": "menu", "rect": [95, 80, 55, 100]}]}
        with patch.object(desk, "scale", return_value=2), patch.object(desk, "target", return_value=state), \
                patch.object(desk, "click", return_value={"clicks_sent": 1}) as click:
            capture = desk.capture_geometry(state)
            self.assertEqual(capture["region"], [20, 20, 300, 360])
            self.assertEqual(desk.app_click(240, 200, capture)["clicks_sent"], 1)
            self.assertEqual(click.call_args.args[:2], (260, 220))
            with self.assertRaises(ValueError):
                desk.app_click(240, 50, capture)
            state["popups"].clear()
            with self.assertRaises(RuntimeError):
                desk.app_click(100, 100, capture)

    def test_metadata_does_not_fetch_loopback(self):
        with patch.object(server.subprocess, "run") as run:
            result = server.image_metadata("http://127.0.0.1/test.png", None)
        self.assertEqual(result["metadata_status"], "not_public_http")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
