# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Turn a tool result into what a chat-completions history can hold: text for the tool message, and pictures or video
for the user message that follows it. Also trims old pictures out of the history."""
import base64
import binascii
import json
import os
import struct
import subprocess
import tempfile

CLIP_TYPES = {".mp4": "video/mp4", ".webm": "video/webm"}
CLIP_LIMIT = 50_000_000
KEEP_VIDEOS = 1
REMOVED = "[older picture or clip removed]"


def image_size(data):
    """(width, height) from raw PNG, JPEG, or WebP bytes (or base64 string), or None if unrecognized."""
    if isinstance(data, str):
        try:
            raw = base64.b64decode(data[:131072], validate=False)
        except (binascii.Error, ValueError):
            return None
    else:
        raw = bytes(data)
    if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR":
        w, h = struct.unpack(">II", raw[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if len(raw) >= 30 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        chunk = raw[12:16]
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", raw[26:30])
            return (w & 0x3FFF, h & 0x3FFF)
        if chunk == b"VP8L" and raw[20] == 0x2F:
            bits = struct.unpack("<I", raw[21:25])[0]
            return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    if len(raw) >= 4 and raw[:2] == b"\xff\xd8":
        i = 2
        while i + 4 <= len(raw):
            while i < len(raw) and raw[i] != 0xFF:
                i += 1
            while i < len(raw) and raw[i] == 0xFF:
                i += 1
            if i >= len(raw):
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > len(raw):
                break
            seg_len = struct.unpack(">H", raw[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > len(raw):
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and seg_len >= 7:
                h, w = struct.unpack(">HH", raw[i + 3:i + 7])
                return (w, h) if w > 0 and h > 0 else None
            i += seg_len
    return None


def _dim_note(data):
    sz = image_size(data)
    return f" ({sz[0]}x{sz[1]} pixels; coordinates 0..{sz[0] - 1}, 0..{sz[1] - 1})" if sz else ""


def data_uri(mime, data):
    return f"data:{mime};base64," + (data if isinstance(data, str) else base64.b64encode(data).decode("ascii"))


def _take_clips(value, found):
    """Collect every {"clip_path" / "_clip_b64"} object and delete the base64 bytes, which must not reach the model as text."""
    if isinstance(value, dict):
        inline = value.pop("_clip_b64", None)
        path = value.get("clip_path")
        if inline is not None or isinstance(path, str):
            found.append((path if isinstance(path, str) else None, inline))
        for item in value.values():
            _take_clips(item, found)
    elif isinstance(value, list):
        for item in value:
            _take_clips(item, found)


def clip_bytes(path, inline):
    """The clip's type and bytes: sent inline by the driver, or read from the file it named on this machine."""
    suffix = os.path.splitext(path or "")[1].lower()
    mime = CLIP_TYPES.get(suffix, "video/mp4")
    if inline is not None:
        try:
            return mime, base64.b64decode(inline, validate=True)
        except (binascii.Error, TypeError, ValueError):
            raise ValueError("the driver sent clip bytes that are not base64") from None
    if suffix not in CLIP_TYPES:
        raise ValueError("the clip path is not an .mp4 or .webm file")
    try:
        if os.path.getsize(path) > CLIP_LIMIT:
            raise ValueError("the clip is too large")
        with open(path, "rb") as stream:
            return mime, stream.read()
    except OSError:
        raise ValueError("the clip file cannot be read on this machine") from None


def frames(video, count):
    """`count` JPEG frames spread evenly from the first to the last frame of the clip."""
    with tempfile.TemporaryDirectory(prefix="aetherion-runner-") as folder:
        source = os.path.join(folder, "clip")
        with open(source, "wb") as stream:
            stream.write(video)
        try:
            done = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", source, "-frames:v", "600", "-strict", "unofficial",
                                   "-q:v", "3", os.path.join(folder, "f%04d.jpg")],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        except FileNotFoundError:
            raise ValueError("ffmpeg is not installed") from None
        except subprocess.TimeoutExpired:
            raise ValueError("ffmpeg took too long") from None
        names = sorted(name for name in os.listdir(folder) if name.endswith(".jpg"))
        if done.returncode != 0 or not names:
            raise ValueError("ffmpeg could not decode the clip")
        if len(names) > count:
            last = len(names) - 1
            names = [names[last if count == 1 else round(i * last / (count - 1))] for i in range(count)]
        out = []
        for name in names:
            with open(os.path.join(folder, name), "rb") as stream:
                out.append(stream.read())
        return out


def convert(result, label, video, clip_frames, max_text):
    """(text, parts) for one tools/call result. `parts` are chat content parts, each picture after a line naming its source."""
    texts, parts, clips = [], [], []
    for block in result.get("content") or []:
        kind = block.get("type")
        if kind == "text":
            text = block.get("text", "")
            try:
                body = json.loads(text)
            except ValueError:
                body = None
            found = []
            _take_clips(body, found)
            if found:
                clips.extend(found)
                text = json.dumps(body, ensure_ascii=False)
            texts.append(text)
        elif kind == "image":
            b64 = block.get("data", "")
            parts.append({"type": "text", "text": f"Picture from {label}{_dim_note(b64)}:"})
            parts.append({"type": "image_url", "image_url": {"url": data_uri(block.get("mimeType", "image/png"), b64)}})
        else:
            texts.append(f"[a {kind} block the runner cannot pass on]")
    for path, inline in dict.fromkeys(clips):
        try:
            mime, data = clip_bytes(path, inline)
            if video:
                parts.append({"type": "text", "text": f"Video clip from {label}:"})
                parts.append({"type": "video_url", "video_url": {"url": data_uri(mime, data)}})
            else:
                stills = frames(data, clip_frames)
                for number, still in enumerate(stills, 1):
                    parts.append({"type": "text", "text": f"Frame {number} of {len(stills)} (oldest first) of the clip from {label}{_dim_note(still)}:"})
                    parts.append({"type": "image_url", "image_url": {"url": data_uri("image/jpeg", still)}})
        except ValueError as exc:
            texts.append(f"[clip not attached: {exc}]")
    text = "\n".join(texts)
    if len(text) > max_text:
        text = f"{text[:max_text]}\n[cut: {len(text) - max_text} more characters]"
    if result.get("isError"):
        text = "ERROR: " + text
    return text or "(no text)", parts


def prune(messages, keep_images):
    """Keep the newest `keep_images` pictures and the newest video clip; older ones become a short note."""
    limit = {"image_url": keep_images, "video_url": KEEP_VIDEOS}
    seen = {"image_url": 0, "video_url": 0}
    for message in reversed(messages):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for index in range(len(content) - 1, -1, -1):
            kind = content[index].get("type")
            if kind in limit:
                seen[kind] += 1
                if seen[kind] > limit[kind]:
                    content[index] = {"type": "text", "text": REMOVED}
