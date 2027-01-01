# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Opt-in, window-only observation. No input or desktop-capture fallback."""

import difflib
import io
import os
import re
import secrets
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageStat

HISTORY_BYTE_LIMIT = 400_000_000


def now():
    return time.monotonic_ns() // 1_000_000


def crop(image, region):
    if region is None:
        return image
    if (len(region) != 4 or any(type(v) is not int for v in region)
            or not (0 <= region[0] < region[2] <= image.width
                    and 0 <= region[1] < region[3] <= image.height)):
        raise ValueError("Region is outside the live frame")
    return image.crop(tuple(region))


def jpeg(image, max_width=960):
    image = image.convert("RGB")
    image.thumbnail((max_width, max_width))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=82)
    return out.getvalue(), image.size, image


def signature(image, region=None):
    return crop(image, region).resize((64, 36)).convert("RGB")


def visual_delta(old, new):
    return max(ImageStat.Stat(ImageChops.difference(old, new)).mean) / 255


def diff_bounds(old, new, region):
    channels = ImageChops.difference(old, new).split()
    hot = ImageChops.lighter(ImageChops.lighter(channels[0], channels[1]), channels[2])
    box = hot.point(lambda v: 255 if v >= 24 else 0).getbbox()
    if box is None:
        return None
    left, top, right, bottom = region
    width, height = right - left, bottom - top
    x, y, r, b = box
    return [left + x * width // hot.width, top + y * height // hot.height,
            left + (r * width + hot.width - 1) // hot.width,
            top + (b * height + hot.height - 1) // hot.height]


def _tesseract(image, psm):
    buf = io.BytesIO()
    image.save(buf, "PNG")
    result = subprocess.run(["tesseract", "stdin", "stdout", "--psm", str(psm)],
                            input=buf.getvalue(), capture_output=True, timeout=2, check=True)
    return " ".join(result.stdout.decode(errors="replace").split())


def ocr(image):
    """Text in a crop. Small or low-contrast crops are enlarged and stretched first, a dark crop is
    also read inverted, and a one-line crop is also read as a single line; the distinct readings are
    joined with ' | ' so a rule can match any of them."""
    gray = ImageOps.autocontrast(image.convert("L"), cutoff=1)
    scale = 3 if min(gray.size) < 60 else 2 if min(gray.size) < 160 else 1
    if scale > 1:
        gray = gray.resize((gray.width * scale, gray.height * scale), Image.Resampling.LANCZOS)
    passes = [(gray, 11)]
    if gray.height * 4 <= gray.width:
        passes.append((gray, 7))
    if ImageStat.Stat(gray).mean[0] < 110:
        passes.append((ImageOps.invert(gray), 7 if gray.height * 4 <= gray.width else 11))
    seen, errors = [], []
    for picture, psm in passes:
        try:
            text = _tesseract(picture, psm)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(exc)
            continue
        if text and text not in seen:
            seen.append(text)
    if len(errors) == len(passes):
        raise errors[0]
    return " | ".join(seen)[:1024]


# Letters and digits OCR swaps in stylised or pixel fonts; both sides are folded before a fuzzy compare.
_CONFUSABLE = str.maketrans({"0": "o", "a": "o", "1": "i", "l": "i", "|": "i", "!": "i",
                             "5": "s", "$": "s", "8": "b"})


def fuzzy_ratio(needle, text):
    """Best similarity (0-1) of needle against any window of text, after folding look-alike characters."""
    needle = "".join(needle.casefold().translate(_CONFUSABLE).split())
    if not needle or not text:
        return 0.0
    best = 0.0
    for chunk in text.split(" | "):                      # the separate OCR readings
        flat = "".join(chunk.casefold().translate(_CONFUSABLE).split())
        # A short word is compared at its own length only: a shorter window would match word fragments.
        for size in ({len(needle)} if len(needle) <= 4 else {len(needle) - 1, len(needle), len(needle) + 1}):
            for start in range(0, max(1, len(flat) - size + 1)):
                ratio = difflib.SequenceMatcher(None, needle, flat[start:start + size], autojunk=False).ratio()
                if ratio > best:
                    best = ratio
                    if best == 1.0:
                        return 1.0
    return best


def text_has(rule, value):
    """Does OCR text satisfy the rule's 'contains' under its match_mode?"""
    needle = rule.get("contains", "")
    mode = rule.get("match_mode", "substring")
    if mode == "fuzzy":
        # A word of four letters or fewer must match exactly once look-alike characters are folded:
        # one wrong letter in "LOSE" is a different word ("norSE" in scene noise scored 0.75).
        short = len("".join(needle.split())) <= 4
        return fuzzy_ratio(needle, value) >= (1.0 if short else rule.get("min_ratio", 0.72))
    value, needle = value.casefold(), needle.casefold()
    if mode == "whole_word":
        return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", value) is not None
    return needle in value


def accessible_text(window, region, frame_width):
    """Best effort, never walk text outside a uniquely identified window."""
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi as A

    A.init()
    desktop = A.get_desktop(0)
    candidates = []
    for i in range(min(desktop.get_child_count(), 80)):
        app = desktop.get_child_at_index(i)
        if app is None:
            continue
        for j in range(min(app.get_child_count(), 30)):
            child = app.get_child_at_index(j)
            if child and child.get_name() == window["title"]:
                candidates.append(child)
    if len(candidates) != 1:
        return None
    root = candidates[0]
    factor = frame_width / window["screen"][0]
    x, y, w, h = window["rect"]
    edges = region or [0, 0, w * factor, h * factor]
    left, top, right, bottom = (x + edges[0] / factor, y + edges[1] / factor,
                                x + edges[2] / factor, y + edges[3] / factor)
    labels, queue, visited, until = [], deque([root]), 0, now() + 90
    while queue and visited < 200 and now() < until:
        node = queue.popleft()
        if node is None:
            continue
        visited += 1
        role = node.get_role_name()
        if "password" in role:
            continue
        if node is not root:
            states = node.get_state_set()
            if states and states.contains(A.StateType.SHOWING) and not states.contains(A.StateType.EDITABLE):
                component = node.get_component()
                if component:
                    rect = component.get_extents(A.CoordType.SCREEN)
                    if (rect and rect.width > 0 and rect.height > 0
                            and left <= rect.x and top <= rect.y
                            and right >= rect.x + rect.width and bottom >= rect.y + rect.height):
                        name = node.get_name()
                        if name:
                            labels.append(name[:200])
        queue.extend(node.get_child_at_index(i) for i in range(min(node.get_child_count(), 24)))
    return " ".join(dict.fromkeys(labels))[:1024] or None


def legible(image):
    lifted = ImageOps.autocontrast(image.convert("RGB"), cutoff=1)
    return lifted.point(lambda v: round(255 * (v / 255) ** .8))


def burst(frames, latest, *, region=None, layout="2x2", window_ms=2500,
          interval_ms=350, diff=False, mode="burst", threshold=.035, enhance="none"):
    if enhance not in {"none", "legible"}:
        raise ValueError("Invalid burst enhance mode")
    started = now()
    columns, rows = {"2x2": (2, 2), "3x2": (3, 2)}[layout]
    slots = columns * rows - int(diff)
    chosen = [(latest, crop(latest.image, region))]
    target = latest.arrival_ms - interval_ms
    for entry in reversed(frames):
        seq, gen, stamp, source = entry
        if latest.arrival_ms - stamp > window_ms:
            break
        if gen != latest.generation or stamp > target:
            continue
        try:
            chosen.append((Frame(seq, gen, stamp, None), crop(source, region)))
        except ValueError:
            continue  # History omits native stream padding.
        target = stamp - interval_ms
        if len(chosen) >= slots:
            break
    chosen.reverse()
    images, tiles, previous = [], [], None
    peak = 0
    for f, image in chosen:
        thumb = image.convert("RGB").resize((96, 54))
        delta = (max(ImageStat.Stat(ImageChops.difference(previous, thumb)).mean) / 255
                 if previous is not None else 1)
        if previous is not None:
            peak = max(peak, delta)
        if delta <= .008:
            tiles[-1]["collapsed"] += 1
            # Keep the freshest timestamp and frame in each identical run.
            tiles[-1].update(seq=f.seq, arrival_ms=f.arrival_ms)
            images[-1] = image
        else:
            tiles.append({"seq": f.seq, "arrival_ms": f.arrival_ms, "collapsed": 0})
            images.append(image)
        previous = thumb
    info = {"tiles": tiles, "peak_delta": round(peak, 4),
            "collapsed_frames": sum(t["collapsed"] for t in tiles)}
    if mode == "latest" or (mode == "auto" and (len(images) < 2 or peak < threshold)):
        encoded = jpeg(chosen[-1][1])
        return {**info, "view": "latest", "build_ms": now() - started}, encoded
    tw, th = images[-1].size
    factor = min(1, 1536 / (columns * tw), 1200 / (rows * th))
    tw, th = max(1, int(tw * factor)), max(1, int(th * factor))
    board = Image.new("RGB", (columns * max(tw, 145), rows * (th + 19)), "#15171b")
    draw = ImageDraw.Draw(board)
    if diff and len(images) > 1:
        changes = ImageChops.difference(images[0].convert("RGB"), images[-1].convert("RGB"))
        images.append(ImageOps.colorize(changes.convert("L").point(lambda x: min(255, x * 4)),
                                        "#111111", "#ff9f35"))
    for index, image in enumerate(images):
        x, y = index % columns * max(tw, 145), index // columns * (th + 19)
        if index < len(tiles):
            tile = tiles[index]
            label = f'#{tile["seq"]} {tile["arrival_ms"] - latest.arrival_ms:+d} ms'
            if tile["collapsed"]:
                label += f' (+{tile["collapsed"]})'
        else:
            label = "First vs last"
        draw.text((x + 3, y + 2), label, fill="white")
        tile = image.resize((tw, th), Image.Resampling.BILINEAR)
        if enhance == "legible" and index < len(tiles):
            tile = legible(tile)
        board.paste(tile, (x, y + 19))
    encoded = jpeg(board, 1536)
    return {**info, "view": "burst", "build_ms": now() - started}, encoded


def video_clip(frames, latest, out_dir, *, region=None, window_ms=3500,
               max_width=480, fps=10, enhance="none"):
    """Encode recent live history into a compact H.264 MP4 bytes payload preserving wall-clock pacing."""
    if enhance not in {"none", "legible"}:
        raise ValueError("Invalid clip enhance mode")
    started = now()
    chosen = []
    cutoff = latest.arrival_ms - window_ms
    for seq, gen, stamp, source in frames:
        if gen != latest.generation or stamp < cutoff:
            continue
        try:
            chosen.append((seq, stamp, crop(source, region)))
        except ValueError:
            continue
    if not chosen or chosen[-1][0] != latest.seq:
        chosen.append((latest.seq, latest.arrival_ms, crop(latest.image, region)))
    sample_img = chosen[-1][2].convert("RGB")
    scale = min(1.0, max_width / max(1, sample_img.width))
    width = max(2, int(round(sample_img.width * scale)))
    height = max(2, int(round(sample_img.height * scale)))
    width -= width % 2
    height -= height % 2
    span_ms = max(0, chosen[-1][1] - chosen[0][1])
    if len(chosen) >= 2 and span_ms >= 150:
        step_ms = 1000.0 / fps
        count = min(100, max(2, int(round(span_ms / step_ms)) + 1))
        sampled = []
        idx = 0
        t0 = chosen[0][1]
        for i in range(count):
            target_ms = t0 + i * step_ms
            while idx + 1 < len(chosen) and chosen[idx + 1][1] <= target_ms:
                idx += 1
            sampled.append(chosen[idx])
    else:
        sampled = [chosen[-1], chosen[-1]]
    raw_frames = []
    cache_resized = {}
    for seq, _, img in sampled:
        buf = cache_resized.get(seq)
        if buf is None:
            rgb = img.convert("RGB")
            if rgb.size != (width, height):
                rgb = rgb.resize((width, height), Image.Resampling.BILINEAR)
            if enhance == "legible":
                rgb = legible(rgb)
            buf = rgb.tobytes()
            cache_resized[seq] = buf
        raw_frames.append(buf)
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    tmp_path = os.path.join(out_dir, f".clip-tmp-{secrets.token_hex(8)}.mp4")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps),
        "-i", "pipe:0",
        "-an", "-c:v", "libx264", "-preset", "ultrafast",
        "-crf", "28", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        tmp_path,
    ]
    try:
        proc = subprocess.run(cmd, input=b"".join(raw_frames), capture_output=True, timeout=8, check=False)
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"ffmpeg clip encode failed: {err or proc.returncode}")
        with open(tmp_path, "rb") as fh:
            mp4_bytes = fh.read()
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass
    info = {
        "view": "clip",
        "source_frames": len(chosen),
        "encoded_frames": len(raw_frames),
        "span_ms": span_ms,
        "fps": fps,
        "seq_start": chosen[0][0],
        "seq_end": chosen[-1][0],
        "video_size": [width, height],
        "video_bytes": len(mp4_bytes),
        "build_ms": now() - started,
    }
    return info, mp4_bytes


@dataclass(frozen=True)
class Frame:
    seq: int
    generation: int
    arrival_ms: int
    image: Image.Image


class RawRing:
    """Preallocated frame references; payloads are replaced, never grown in place."""
    def __init__(self, slots):
        self.maxlen = slots
        self.slots = [None] * slots
        self.head = self.count = 0

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError(index)
        return self.slots[(self.head + index) % self.maxlen]

    def clear(self):
        while self.count:
            self.popleft()

    def popleft(self):
        value = self[0]
        self.slots[self.head] = None
        self.head = (self.head + 1) % self.maxlen
        self.count -= 1
        return value

    def append(self, item):
        if self.count == self.maxlen:
            self.popleft()
        self.slots[(self.head + self.count) % self.maxlen] = item
        self.count += 1


class Watch:
    def __init__(self, rules):
        if not 1 <= len(rules) <= 8 or len({r["name"] for r in rules}) != len(rules):
            raise ValueError("Use 1–8 uniquely named rules")
        for rule in rules:
            kind = rule["kind"]
            if not isinstance(rule["name"], str) or not 1 <= len(rule["name"]) <= 80:
                raise ValueError("Rule names must be between 1 and 80 characters")
            for key in ("contains", "when_dialog"):
                if key in rule and (not isinstance(rule[key], str) or len(rule[key]) > 128):
                    raise ValueError(f"{key} must be a short string")
            if kind not in {"dialog", "text", "still", "visual_change", "timeout"}:
                raise ValueError("Unknown live rule kind")
            if rule.get("match_mode", "substring") not in {"substring", "whole_word", "fuzzy"}:
                raise ValueError("Unknown text match mode")
            if "min_ratio" in rule and not 0.5 <= rule["min_ratio"] <= 1:
                raise ValueError("min_ratio must be between 0.5 and 1")
            if rule.get("match_mode") == "fuzzy" and len("".join(rule.get("contains", "").split())) < 3:
                raise ValueError("fuzzy matching needs at least 3 characters in contains")
            if rule.get("compare", "previous") not in {"previous", "baseline"}:
                raise ValueError("compare must be 'previous' or 'baseline'")
            if "compare" in rule and kind != "visual_change":
                raise ValueError("compare applies to visual_change rules only")
            if kind == "text" and not rule.get("region"):
                raise ValueError("Text rules require a small region")
            if not 0 < rule.get("threshold", 0.045) <= 1:
                raise ValueError("threshold must be in (0, 1]")
            if "still_ms" in rule and not 50 <= rule["still_ms"] <= 5000:
                raise ValueError("still_ms must be between 50 and 5000")
            if "after_ms" in rule and not 50 <= rule["after_ms"] <= 25000:
                raise ValueError("after_ms must be between 50 and 25000")
        self.rules = rules
        self.state = {}
        self.events = deque(maxlen=8)
        self.dropped = 0
        self.waiting = False
        self.closed = False
        self.baseline = None
        self.baseline_ready = True
        self.started_ms = now()
        self.ocr_attempts = 0
        self.ocr_errors = 0
        self.last_ocr_ms = None
        self.matched = 0

    def rule_state(self):
        """What each rule has measured so far: lets a caller see why a rule did not fire."""
        out = []
        for rule in self.rules:
            memo, kind = self.state.get(rule["name"], {}), rule["kind"]
            row = {"rule": rule["name"], "kind": kind}
            if kind in {"visual_change", "still"}:
                row.update(threshold=rule.get("threshold", 0.045), peak_delta=round(memo.get("peak", 0), 4),
                           compare=rule.get("compare", "previous") if kind == "visual_change" else None)
                if row["compare"] is None:
                    row.pop("compare")
            elif kind == "text":
                needle = rule.get("contains", "")
                first, last = memo.get("text_first"), memo.get("text")
                def has(value):
                    if value is None or not needle:
                        return None
                    return text_has(rule, value)
                row.update(contains=needle, transition=rule.get("transition", "appears"),
                           text_at_registration=None if first is None else first[:160],
                           text_latest=None if last is None else last[:160],
                           contains_at_registration=has(first), contains_latest=has(last))
                if rule.get("match_mode") == "fuzzy" and needle:
                    row.update(match_mode="fuzzy", min_ratio=rule.get("min_ratio", 0.72),
                               ratio_latest=None if last is None else round(fuzzy_ratio(needle, last), 2))
            out.append(row)
        return out

    def prime(self, frame, dialogs):
        # Establish fast-rule baselines before acknowledging registration.
        for _ in self.evaluate(frame, dialogs):
            pass
        if any(r["kind"] == "text" for r in self.rules):
            self.baseline = frame
            self.baseline_ready = False

    def evaluate(self, frame, dialogs, text_only=False, window=None):
        for rule in self.rules:
            name, kind = rule["name"], rule["kind"]
            if (kind == "text") != text_only:
                continue
            memo = self.state.setdefault(name, {})
            if memo.get("generation") != frame.generation:
                memo.clear()
                memo["generation"] = frame.generation
            if kind == "dialog":
                previous = memo.get("dialogs")
                memo["dialogs"] = dialogs
                if previous is not None and previous != dialogs:
                    needle = rule.get("contains", "").casefold()
                    direction = rule.get("transition", "either")
                    opened = [v for k, v in dialogs.items() if k not in previous
                              and needle in v.get("title", "").casefold() and direction != "disappears"]
                    closed = [v for k, v in previous.items() if k not in dialogs
                              and needle in v.get("title", "").casefold() and direction != "appears"]
                    if opened or closed:
                        yield rule, {"opened": opened, "closed": closed}, None
                continue
            if kind == "timeout":
                if not memo.get("fired") and now() - self.started_ms >= rule.get("after_ms", 1000):
                    memo["fired"] = True
                    yield rule, {"elapsed_ms": now() - self.started_ms}, None
                continue
            if "when_dialog" in rule and not any(rule["when_dialog"].casefold()
                    in popup.get("title", "").casefold() for popup in dialogs.values()):
                memo.clear()
                continue
            if memo.get("seq") == frame.seq:
                continue
            memo["seq"] = frame.seq
            try:
                image = crop(frame.image, rule.get("region"))
            except ValueError:
                continue  # A resize may invalidate the region, never broaden it.
            thumb = signature(image)
            previous = memo.get("thumb")
            memo["thumb"] = thumb
            delta = visual_delta(previous, thumb) if previous else 0
            threshold = rule.get("threshold", 0.045)
            if kind != "text":
                memo["peak"] = max(memo.get("peak", 0), delta)
            if kind == "visual_change":
                reference = previous
                if rule.get("compare", "previous") == "baseline":
                    # A fade or a slow load never moves much between two frames;
                    # measure the drift from the picture the rule was armed on.
                    reference = memo.setdefault("base", previous or thumb)
                    delta = visual_delta(reference, thumb)
                    memo["peak"] = max(memo.get("peak_base", 0), delta)
                    memo["peak_base"] = memo["peak"]
                active = delta >= threshold
                if active and not memo.get("active"):
                    area = rule.get("region") or [0, 0, frame.image.width, frame.image.height]
                    yield rule, {"delta": round(delta, 4), "compare": rule.get("compare", "previous"),
                                 "changed_bounds": diff_bounds(reference, thumb, area)}, image
                memo["active"] = active
            elif kind == "still":
                stamp = frame.arrival_ms
                if stamp - memo.get("last", stamp) > 250:
                    memo.pop("quiet", None)
                    memo["armed"] = False
                memo["last"] = stamp
                if delta >= threshold:
                    memo["armed"] = True
                    memo.pop("quiet", None)
                elif delta <= threshold / 2 and memo.get("armed"):
                    quiet = memo.setdefault("quiet", stamp)
                    if stamp - quiet >= rule.get("still_ms", 350):
                        memo["armed"] = False
                        memo.pop("quiet", None)
                        yield rule, {"still_ms": stamp - quiet}, image
                else:
                    memo.pop("quiet", None)
            elif kind == "text":
                # OCR is rate limited and off the capture path. Compare against
                # the last OCR input, not the last frame while OCR is cooling down.
                baseline = memo.get("ocr_thumb")
                if now() - memo.get("ocr_at", -1000) < 250:
                    continue
                if baseline and visual_delta(baseline, thumb) < .001:
                    continue
                memo["ocr_at"] = now()
                source = "ocr"
                try:
                    text = None
                    if rule.get("text_source") == "accessibility" and window:
                        try:
                            text = accessible_text(window, rule.get("region"), frame.image.width)
                        except Exception:
                            text = None
                        if text is not None:
                            source = "accessibility"
                    if text is None:
                        self.ocr_attempts += 1
                        text = ocr(image)
                        self.last_ocr_ms = now()
                except (OSError, subprocess.SubprocessError) as exc:
                    self.ocr_errors += 1
                    yield rule, {"error": f"OCR unavailable: {type(exc).__name__}"}, None
                    continue
                old = memo.get("text")
                memo.update(text=text, ocr_thumb=thumb)
                memo.setdefault("text_first", text)
                needle = rule.get("contains", "").casefold()
                def has_needle(value):
                    return text_has(rule, value)
                direction = rule.get("transition", "appears")
                if old is not None and text != old and (
                        (not needle and ((text and direction != "disappears")
                                         or (old and not text and direction != "appears")))
                        or (needle and has_needle(text) and not has_needle(old)
                            and direction != "disappears")
                        or (needle and has_needle(old) and not has_needle(text)
                            and direction != "appears")):
                    yield rule, {"before": old, "after": text, "source": source}, image


class Feed:
    def __init__(self, window, inspect, idle_ms):
        self.id = secrets.token_urlsafe(18)
        self.window = window
        self.inspect = inspect
        self.cv = threading.Condition()
        self.frame = None
        self.stamps = deque(maxlen=512)
        self.history = RawRing(64)
        self.history_bytes = 0
        self.decisions = OrderedDict()
        self.history_interval_ms = 85
        self.job = None
        self.seq = 0
        self.generation = 0
        self.geometry = None
        self.dialogs = {}
        self.dialogs_ms = 0
        self.last_state = None
        self.checked_ms = 0
        self.status = "starting"
        self.error = None
        self.watches = {}
        self.watch_revision = 0
        self.idle_ms = idle_ms
        self.used = now()
        self.stop = threading.Event()

    def start(self):
        threading.Thread(target=self.capture, daemon=True).start()
        threading.Thread(target=self.detect, args=(False,), daemon=True).start()
        threading.Thread(target=self.detect, args=(True,), daemon=True).start()
        threading.Thread(target=self.remember, daemon=True).start()

    def close(self, reason="closed"):
        with self.cv:
            if not self.stop.is_set():
                self.status = reason
                self.stop.set()
                self.frame = None
                self.history.clear()
                self.history_bytes = 0
                self.decisions.clear()
                self.cv.notify_all()

    def update_window(self, state):
        dialogs = {p["id"]: p for p in state.get("popups", [])}
        geometry = (tuple(state["rect"]), tuple(state["screen"]), state.get("monitors"))
        with self.cv:
            if self.stop.is_set():
                return
            if geometry != self.geometry:
                self.geometry = geometry
                self.generation += 1
                self.frame = None
                self.history.clear()
                self.history_bytes = 0
            self.last_state = state
            self.checked_ms = now()
            if dialogs != self.dialogs:
                self.dialogs = dialogs
                self.dialogs_ms = self.checked_ms
                self.cv.notify_all()

    def publish(self, image, stamp):
        with self.cv:
            if self.stop.is_set() or not self.last_state:
                return
            if self.frame and self.frame.image.size != image.size:
                self.generation += 1
                self.history.clear()
                self.history_bytes = 0
            self.seq += 1
            self.frame = Frame(self.seq, self.generation, stamp, image)
            self.stamps.append((self.seq, self.generation, stamp))
            self.status = "live"
            self.cv.notify_all()

    def remember_decision(self, frame, region):
        key = (frame.seq, frame.generation)
        self.decisions[key] = (region, signature(frame.image, region))
        self.decisions.move_to_end(key)
        if len(self.decisions) > 32:
            self.decisions.popitem(last=False)

    def capture(self):
        pipeline = session = conn = context = None
        sub = None
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gio, GLib, Gst
            Gst.init(None)
            context = GLib.MainContext.new()
            context.push_thread_default()
            conn = Gio.DBusConnection.new_for_address_sync(
                os.environ.get("DBUS_SESSION_BUS_ADDRESS") or
                f"unix:path=/run/user/{os.getuid()}/bus",
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
            name = "org.gnome.Mutter.ScreenCast"

            def call(path, interface, method, args=None):
                return conn.call_sync(name, path, interface, method, args, None,
                                      Gio.DBusCallFlags.NONE, 2000, None).unpack()

            state = self.inspect(self.window)
            if not state["visible"]:
                raise RuntimeError("Attached window is not visible on its workspace")
            self.update_window(state)
            session, = call("/org/gnome/Mutter/ScreenCast", name, "CreateSession",
                            GLib.Variant("(a{sv})", ({},)))
            stream, = call(session, name + ".Session", "RecordWindow",
                           GLib.Variant("(a{sv})", ({
                               "window-id": GLib.Variant("t", int(self.window.rsplit(":", 1)[1])),
                               "cursor-mode": GLib.Variant("u", 0),
                           },)))
            nodes = []
            sub = conn.signal_subscribe(name, name + ".Stream", "PipeWireStreamAdded",
                                        stream, None, Gio.DBusSignalFlags.NONE,
                                        lambda *a: nodes.extend(a[5].unpack()))
            call(session, name + ".Session", "Start")
            until = now() + 2500
            while not nodes and now() < until and not self.stop.wait(0.01):
                while context.pending():
                    context.iteration(False)
            if self.stop.is_set():
                return
            if not nodes:
                raise RuntimeError("Mutter did not publish a window capture node")
            pipeline = Gst.parse_launch(
                f"pipewiresrc path={int(nodes[0])} ! queue max-size-buffers=1 "
                "max-size-bytes=0 max-size-time=0 leaky=downstream ! videoconvert "
                "! video/x-raw,format=RGBx ! appsink name=frames max-buffers=1 drop=true sync=false")
            sink = pipeline.get_by_name("frames")
            if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("Cannot start the PipeWire capture pipeline")
            bus = pipeline.get_bus()
            first_frame_until = now() + 4000
            while not self.stop.is_set():
                if now() - self.used > self.idle_ms:
                    self.close("idle_timeout")
                    break
                if now() - self.checked_ms >= 100:
                    state = self.inspect(self.window)
                    if not state["visible"]:
                        self.close("window_hidden")
                        break
                    self.update_window(state)
                msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
                if msg:
                    raise RuntimeError(str(msg.parse_error()[0]) if msg.type == Gst.MessageType.ERROR
                                       else "Window capture ended")
                sample = sink.emit("try-pull-sample", 35 * Gst.MSECOND)
                if sample is None:
                    if not self.seq and now() > first_frame_until:
                        raise RuntimeError("No frame arrived from the native window stream")
                    continue
                stamp = now()
                caps = sample.get_caps().get_structure(0)
                width, height = caps.get_value("width"), caps.get_value("height")
                if not 0 < width * height <= 16_777_216:
                    raise RuntimeError("Window capture exceeds the live pixel budget")
                buffer = sample.get_buffer()
                if buffer.get_size() != width * height * 4:
                    raise RuntimeError("Unexpected native RGBx buffer layout")
                data = buffer.extract_dup(0, buffer.get_size())
                image = Image.frombuffer("RGBX", (width, height), data, "raw", "RGBX", 0, 1)
                self.publish(image, stamp)
        except Exception as exc:
            self.error = str(exc)
            self.close("unavailable")
        finally:
            if pipeline:
                pipeline.set_state(Gst.State.NULL)
            if session:
                try:
                    call(session, name + ".Session", "Stop")
                except Exception:
                    pass
            if conn:
                if sub:
                    conn.signal_unsubscribe(sub)
                conn.close_sync(None)
            if context:
                context.pop_thread_default()

    def detect(self, text_only):
        seen = None
        while not self.stop.is_set():
            with self.cv:
                key = (self.seq, self.dialogs_ms, self.watch_revision)
                timer = not text_only and any(r["kind"] == "timeout" for w in self.watches.values() for r in w.rules)
                if (key == seen and not timer) or self.frame is None or not self.watches:
                    self.cv.wait(0.1)
                    continue
                if key == seen:
                    self.cv.wait(0.025)
                seen = key
                frame, dialogs, dialogs_ms, window, watches = (
                    self.frame, self.dialogs, self.dialogs_ms, self.last_state, tuple(self.watches.values()))
            for watch in watches:
                if text_only and watch.baseline is not None:
                    baseline, watch.baseline = watch.baseline, None
                    errors = list(watch.evaluate(baseline, dialogs, True, window))
                    with self.cv:
                        watch.baseline_ready = True
                        for rule, change, _ in errors:
                            watch.events.append(({"rule": rule["name"], "kind": rule["kind"],
                                                  "change": change, "detected_ms": now()}, None))
                        self.cv.notify_all()
                for rule, change, image in watch.evaluate(frame, dialogs, text_only, window):
                    event = {"rule": rule["name"], "kind": rule["kind"], "change": change,
                             "region": rule.get("region"),
                             "frame_seq": frame.seq, "generation": frame.generation,
                             "frame_arrival_ms": frame.arrival_ms, "detected_ms": now()}
                    if rule["kind"] == "dialog":
                        event["observed_ms"] = dialogs_ms
                    evidence = None
                    if image is not None:
                        evidence = image.convert("RGB")
                        evidence.thumbnail((640, 640), Image.Resampling.BILINEAR)
                    with self.cv:
                        if self.stop.is_set() or watch.closed:
                            break
                        if len(watch.events) == watch.events.maxlen:
                            watch.dropped += 1
                        watch.matched += 1
                        watch.events.append((event, evidence))
                        self.cv.notify_all()

    def remember(self):
        seen, last = 0, 0
        while not self.stop.is_set():
            with self.cv:
                frame = self.frame
                if not frame or seen == frame.seq or frame.arrival_ms - last < self.history_interval_ms:
                    self.cv.wait(.125)
                    continue
                seen, last = frame.seq, frame.arrival_ms
                region = self.metadata(frame)["window_region_hint"]
            image = crop(frame.image, region).convert("RGB")
            # Pillow stores RGB image rows with four bytes per pixel internally.
            size = image.width * image.height * 4
            # Keep near five seconds at ~10-12 Hz for small/medium windows, trading sampling rate
            # down to 5 Hz for huge windows rather than immediately losing history.
            self.history_interval_ms = max(85, min(200, int(5000 * size / HISTORY_BYTE_LIMIT)))
            with self.cv:
                if self.stop.is_set() or frame.generation != self.generation:
                    continue
                while self.history and (len(self.history) == self.history.maxlen
                                        or self.history[0][2] < last - 5000
                                        or self.history_bytes + size > HISTORY_BYTE_LIMIT):
                    _, _, _, old = self.history.popleft()
                    self.history_bytes -= old.width * old.height * 4
                self.history.append((frame.seq, frame.generation, frame.arrival_ms, image))
                self.history_bytes += size

    def metadata(self, frame=None):
        with self.cv:
            result = {"feed": self.id, "window_id": self.window, "status": self.status, "source": "mutter_record_window",
                      "history_frames": len(self.history), "history_bytes": self.history_bytes,
                      "history_interval_ms": self.history_interval_ms,
                      "history_span_ms": self.history[-1][2] - self.history[0][2] if self.history else 0}
            if frame is None and self.status == "live" and self.frame is None:
                result["status"] = "awaiting_frame"
            if self.error:
                result["error"] = self.error
            if frame:
                result.update(seq=frame.seq, generation=frame.generation, arrival_ms=frame.arrival_ms,
                              age_ms=max(0, now() - frame.arrival_ms), timestamp_source="host_monotonic_arrival",
                              width=frame.image.width, height=frame.image.height)
                if self.geometry:
                    rect, screen, _ = self.geometry
                    factor = frame.image.width / screen[0]
                    result["window_region_hint"] = [0, 0, min(frame.image.width, round(rect[2] * factor)),
                                                    min(frame.image.height, round(rect[3] * factor))]
            return result


class Feeds:
    def __init__(self, inspect):
        self.inspect = inspect
        self.by_scope = {}

    def close(self, scope, reason="closed"):
        feed = self.by_scope.pop(scope, None)
        if feed:
            feed.close(reason)

    def open(self, scope, window, idle_ms):
        if not window:
            raise ValueError("Attach to a window before opening a live feed")
        for owner, feed in list(self.by_scope.items()):
            if feed.stop.is_set():
                self.close(owner)
        if len(self.by_scope) >= 4 and scope not in self.by_scope:
            raise ValueError("Live feed limit reached")
        self.close(scope, "replaced")
        feed = Feed(window, self.inspect, idle_ms)
        self.by_scope[scope] = feed
        feed.start()
        return feed

    def get(self, scope, ident):
        feed = self.by_scope.get(scope)
        if not feed or feed.id != ident:
            raise ValueError("No such live feed in this agent session")
        feed.used = now()
        return feed
