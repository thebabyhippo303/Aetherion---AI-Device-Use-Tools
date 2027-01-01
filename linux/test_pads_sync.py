# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import mpad_backend
import pads


class TestPadsSync(unittest.TestCase):
    def test_mpad_backend_sync_barrier_aligns_four_pads(self):
        d = tempfile.mkdtemp(prefix="mpad-sync-test-")
        events = []
        ev_lock = threading.Lock()

        def fake_ev(fd, t, c, v):
            if t == mpad_backend.EV_KEY and c == mpad_backend.BTN["START"]:
                with ev_lock:
                    events.append((time.monotonic(), fd, v))

        fifos = []
        logs = []
        threads = []
        with mock.patch.object(mpad_backend, "ev", side_effect=fake_ev):
            for k in range(1, 5):
                fifo = os.path.join(d, "pad%d.fifo" % k)
                os.mkfifo(fifo, 0o666)
                log = open(os.path.join(d, "pad%d.log" % k), "a", encoding="utf-8")
                fifos.append(fifo)
                logs.append(log)
                th = threading.Thread(target=mpad_backend.serve, args=(k, k, fifo, log), daemon=True)
                th.start()
                threads.append(th)

            # Skew P1 with an earlier 120ms A hold, then issue a synchronized 4-pad START press.
            with open(fifos[0], "w") as f:
                f.write("press A 0.12\n")
            for fifo in fifos:
                with open(fifo, "w") as f:
                    f.write("sync 1 4 press START 0.10\n")
                    f.write("quit\n")

            for th in threads:
                th.join(4.0)
            for log in logs:
                log.close()

        downs = {fd: t for t, fd, v in events if v == 1}
        ups = {fd: t for t, fd, v in events if v == 0}
        self.assertEqual(set(downs.keys()), {1, 2, 3, 4})
        self.assertEqual(set(ups.keys()), {1, 2, 3, 4})
        self.assertLess(max(downs.values()) - min(downs.values()), 0.04)
        self.assertLess(max(ups.values()) - min(ups.values()), 0.04)

    def test_pads_bank_stamps_clean_command_and_sends_sync_wire(self):
        d = tempfile.mkdtemp(prefix="pads-wire-test-")
        bank = pads.Bank()
        bank.dir = d
        bank.count = 4
        bank.log = open(os.path.join(d, "skill_calls.log"), "a", encoding="utf-8")
        written = []

        class FakeProc:
            def poll(self): return None

        bank.proc = FakeProc()

        def fake_write(pad, cmd, wire=None):
            written.append((pad, cmd, wire))
            bank._stamp(pad, cmd)

        try:
            with mock.patch.object(bank, "_write", side_effect=fake_write):
                res = bank.press(["press START 0.2", "P2 press A 0.1"])
            self.assertEqual(res, {"sent": 2, "pads": 4})
        finally:
            bank.log.close()

        # Multi-pad command gets a shared sync tag; single-pad command does not.
        multi = [w for w in written if w[1] == "press START 0.2"]
        self.assertEqual(len(multi), 4)
        self.assertEqual({w[2] for w in multi}, {"sync 1 4 press START 0.2"})
        single = [w for w in written if w[1] == "press A 0.1"]
        self.assertEqual(single, [(2, "press A 0.1", "press A 0.1")])

        # skill_calls.log keeps canonical command text without internal sync prefixes.
        with open(os.path.join(d, "skill_calls.log"), encoding="utf-8") as fh:
            log_lines = fh.read().splitlines()
        self.assertEqual(len(log_lines), 5)
        self.assertTrue(all("sync " not in ln for ln in log_lines))


if __name__ == "__main__":
    unittest.main()
