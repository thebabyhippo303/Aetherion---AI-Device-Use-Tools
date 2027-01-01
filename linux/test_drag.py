# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""drag: the button goes down at the start, the pointer moves in steps, and the button always comes up."""
import subprocess
import unittest
from unittest.mock import patch

import server


class DragTest(unittest.TestCase):
    def setUp(self):
        self.desk = server.Desktop()
        self.desk.input_guard = None
        self.calls = []
        self.moves = patch.object(self.desk, "move", side_effect=self._move)
        self.ydo = patch.object(self.desk, "ydo", side_effect=lambda *a: self.calls.append(("ydo",) + a))
        self.moves.start(); self.ydo.start()

    def tearDown(self):
        patch.stopall()

    def _move(self, x, y):
        self.calls.append(("move", round(x, 3), round(y, 3)))
        return {"scale": 1.0, "logical_x": x, "logical_y": y}

    def test_order_and_steps(self):
        out = self.desk.drag(10, 20, 110, 20, steps=4, hold_ms=0)
        self.assertEqual(self.calls[0], ("move", 10, 20))
        self.assertEqual(self.calls[1], ("ydo", "click", "0x40"))
        self.assertEqual([c for c in self.calls if c[0] == "move"][-1], ("move", 110, 20))
        self.assertEqual(sum(1 for c in self.calls if c[0] == "move"), 5)  # start + 4 steps
        self.assertEqual(self.calls[-1], ("ydo", "click", "0x80"))
        self.assertEqual(out["drags_sent"], 1)
        self.assertEqual(out["stop_reason"], "completed")

    def test_right_button_codes(self):
        self.desk.drag(0, 0, 5, 5, button="right", steps=1, hold_ms=0)
        self.assertIn(("ydo", "click", "0x41"), self.calls)
        self.assertEqual(self.calls[-1], ("ydo", "click", "0x81"))

    def test_released_when_a_move_fails(self):
        n = {"i": 0}
        def flaky(x, y):
            n["i"] += 1
            if n["i"] == 3:
                raise subprocess.SubprocessError("lost the pointer")
            return self._move(x, y)
        self.moves.stop()
        with patch.object(self.desk, "move", side_effect=flaky):
            out = self.desk.drag(0, 0, 100, 0, steps=5, hold_ms=0)
        self.assertEqual(self.calls[-1], ("ydo", "click", "0x80"))
        self.assertEqual(out["stop_reason"], "input_error")

    def test_rejects_bad_points(self):
        with self.assertRaises(ValueError):
            self.desk.drag(float("nan"), 0, 1, 1)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
