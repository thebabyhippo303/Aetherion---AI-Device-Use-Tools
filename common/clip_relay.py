# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Stage a remote computer-use clip from the existing MCP reply, not a second SSH connection."""
import base64
import json
import uuid

import screen_cache


def stage_reply(raw):
    # Ordinary screenshot replies can be many MB. Do not deserialize them.
    # The key may be in a JSON object or in an escaped MCP text block.
    if b'"_clip_b64' not in raw:
        return raw
    try:
        msg = json.loads(raw)
    except ValueError:
        return raw
    result = msg.get("result") if isinstance(msg, dict) else None
    if not isinstance(result, dict):
        return raw
    staged = {}

    def stage(payload):
        if not isinstance(payload, dict):
            return False
        changed = False
        for obj in (payload, payload.get("clip")):
            if not isinstance(obj, dict) or "_clip_b64" not in obj:
                continue
            changed = True
            encoded = obj.pop("_clip_b64")
            remote = obj.pop("clip_path", None)
            if not isinstance(remote, str) or not remote:
                obj["clip_stage_error"] = "remote clip has no path"
                continue
            obj["remote_clip_path"] = remote
            try:
                key = (remote, encoded)
                if key not in staged:
                    data = base64.b64decode(encoded, validate=True)
                    if not data or obj.get("video_bytes", len(data)) != len(data):
                        raise ValueError("invalid clip byte count")
                    staged[key] = str(screen_cache.store("computer-use", f"clip-remote-{uuid.uuid4().hex}.mp4", data))
                obj["clip_path"] = staged[key]
            except (OSError, ValueError, TypeError) as exc:
                obj["clip_stage_error"] = f"could not stage the remote clip: {exc}"
        return changed

    changed = stage(result)
    changed |= stage(result.get("structuredContent"))
    for block in result.get("content", []):
        if not isinstance(block, dict) or block.get("type") != "text" or '"_clip_b64' not in block.get("text", ""):
            continue
        try:
            payload = json.loads(block["text"])
        except ValueError:
            continue
        if stage(payload):
            changed = True
            block["text"] = json.dumps(payload, separators=(",", ":"))
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode() if changed else raw
