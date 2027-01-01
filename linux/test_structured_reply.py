# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""reply(): structuredContent carries the whole tool reply (not only the state), so a client that shows only it (structuredContent-only clients) sees the result."""
import io
import json
import unittest
from unittest.mock import MagicMock, patch

import server


class StructuredReply(unittest.TestCase):
    def _reply(self, body_text):
        desk = MagicMock(); desk.user_state.return_value = {"idle": True}
        server.LIVE_LOCAL.reporter = desk
        server.CALL_SCOPES[7] = "scope"
        out = io.StringIO()
        with patch.object(server.sys, "stdout", out), patch.dict(server.ATTACHMENTS, {}, clear=True):
            server.reply(7, {"content": [{"type": "text", "text": body_text}]})
        return json.loads(out.getvalue())["result"]

    def test_dict_reply_is_whole_in_structured_content(self):
        r = self._reply(json.dumps({"dir": "/x", "pads": ["P1"]}))
        self.assertEqual(r["structuredContent"]["dir"], "/x")
        self.assertEqual(r["structuredContent"]["pads"], ["P1"])
        self.assertIn("state", r["structuredContent"])
        self.assertEqual(json.loads(r["content"][0]["text"]), r["structuredContent"])

    def test_list_reply_goes_under_result(self):
        r = self._reply(json.dumps([{"id": 1}]))
        self.assertEqual(r["structuredContent"]["result"], [{"id": 1}])
        self.assertIn("state", r["structuredContent"])

    def test_plain_text_error_is_kept(self):
        r = self._reply("launch failed: no such file")
        self.assertEqual(r["structuredContent"]["error"], "launch failed: no such file")
        self.assertIn("state", r["structuredContent"])


if __name__ == "__main__":
    unittest.main()
