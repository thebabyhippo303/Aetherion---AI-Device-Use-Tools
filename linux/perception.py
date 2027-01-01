# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Geometry and pixel-only perception for Aetherion. Coordinates are capture pixels."""

import math
from itertools import groupby

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage, signal


def intersection(a, b):
    return [max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])]


def area(box):
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def touches(a, b):
    return bool(area(intersection(a, b)))


def expand(box, pad, bounds):
    return intersection([box[0]-pad, box[1]-pad, box[2]+pad, box[3]+pad], bounds)


def coalesce(boxes):
    merged = []
    for box in boxes:
        index = 0
        while index < len(merged):
            other = merged[index]
            if touches(box, other):
                box = [min(box[0], other[0]), min(box[1], other[1]),
                       max(box[2], other[2]), max(box[3], other[3])]
                merged.pop(index)
                index = 0
            else:
                index += 1
        merged.append(box)
    return merged


def candidate(box, source, role, label, score, clickable=False, **extra):
    return dict(box=list(box), source=source, role=role, label=" ".join(label.split())[:240],
                confidence=score, clickable=clickable, **extra)


def equivalent(a, b):
    shared = area(intersection(a["box"], b["box"]))
    aa, bb = area(a["box"]), area(b["box"])
    return shared > 0 and (shared / (aa + bb - shared) >= .6 or
                           shared >= .9 * min(aa, bb) and min(aa, bb) >= .6 * max(aa, bb))


def merge(candidates, previous=(), next_id=1, limit=160):
    # Keep distinct overlapping controls from the same semantic source.
    members = []
    rank = {"dom": 4, "atspi": 3, "visual": 2, "ocr": 1}
    for item in sorted(candidates, key=lambda e: (-rank[e["source"]], -e["confidence"])):
        if not area(item["box"]):
            continue
        if item["source"] == "ocr":
            hosts = [m for m in members if m["clickable"] and
                     area(intersection(item["box"], m["box"])) >= .92 * area(item["box"])]
            if hosts:
                host = min(hosts, key=lambda m: area(m["box"]))
                host["evidence"].append(item)
                if not host["label"] and item["confidence"] >= .7:
                    host["label"] = item["label"]
                continue
        match = next((m for m in members if equivalent(m, item) and
                      not any(e["source"] == item["source"] for e in m["evidence"]) and
                      (not m["label"] or not item["label"] or
                       m["label"].casefold() == item["label"].casefold())), None)
        if match is None:
            members.append({**item, "evidence": [item]})
        else:
            match["evidence"].append(item)
            match["label"] = match["label"] or item["label"]
            match["clickable"] |= item["clickable"]
            match["confidence"] = max(match["confidence"], item["confidence"])

    used = set()
    for item in sorted(members, key=lambda e: (not e["clickable"], -e["confidence"],
                                               e["box"][1], e["box"][0]))[:limit]:
        old = next((e for e in previous if e["id"] not in used and equivalent(e, item) and
                    e["role"] == item["role"] and e["label"] == item["label"]), None)
        if old:
            ident = old["id"]
        else:
            ident, next_id = next_id, next_id + 1
        used.add(ident)
        item["id"] = ident
        item["sources"] = sorted({e["source"] for e in item["evidence"]})
    return sorted((m for m in members if "id" in m), key=lambda e: e["id"]), next_id


def text_candidates(words):
    for _, group in groupby(words, lambda w: w["line"]):
        row = list(group)
        # Split large horizontal gaps, rather than fusing unrelated columns.
        chunks = [[]]
        for word in row:
            if chunks[-1]:
                last = chunks[-1][-1]
                if word["x"] - (last["x"] + last["width"]) > max(12, word["height"] * 1.4):
                    chunks.append([])
            chunks[-1].append(word)
        for chunk in chunks:
            box = [min(w["x"] for w in chunk), min(w["y"] for w in chunk),
                   max(w["x"]+w["width"] for w in chunk), max(w["y"]+w["height"] for w in chunk)]
            yield candidate(box, "ocr", "text", " ".join(w["text"] for w in chunk),
                            min(.95, sum(w.get("confidence", 64) for w in chunk) / len(chunk) / 100))


def visual_candidates(image, region):
    """Local contour/shape detector. Scores are heuristic, not calibrated."""
    x0, y0, x1, y1 = region
    rgb = np.asarray(image.crop(region).convert("RGB"), dtype=np.int16)
    if min(rgb.shape[:2]) < 12:
        return []
    dx = np.max(np.abs(rgb[:, 1:] - rgb[:, :-1]), axis=2)
    dy = np.max(np.abs(rgb[1:] - rgb[:-1]), axis=2)
    edge = np.zeros(rgb.shape[:2], bool)
    edge[:, 1:] |= dx > 30
    edge[1:] |= dy > 30
    joined = ndimage.binary_closing(edge, iterations=2) | edge
    labels, _ = ndimage.label(joined, np.ones((3, 3), bool))
    found = []
    for sl in ndimage.find_objects(labels):
        if sl is None:
            continue
        ys, xs = sl
        w, h = xs.stop-xs.start, ys.stop-ys.start
        if not (14 <= w <= 620 and 14 <= h <= 210 and .35 <= w/h <= 14):
            continue
        if xs.start == 0 or ys.start == 0 or xs.stop == rgb.shape[1] or ys.stop == rgb.shape[0]:
            continue
        local = edge[sl]
        sides = [local[:4].any(axis=0).mean(), local[-4:].any(axis=0).mean(),
                 local[:, :4].any(axis=1).mean(), local[:, -4:].any(axis=1).mean()]
        rectangular = min(sides) >= .48
        icon = .55 <= w/h <= 1.8 and 16 <= min(w, h) <= 72 and .16 <= local.mean() <= .66
        if rectangular or icon:
            found.append(candidate([x0+xs.start-1, y0+ys.start-1, x0+xs.stop, y0+ys.stop],
                                   "visual", "button candidate" if rectangular else "icon candidate",
                                   "", .56 if rectangular else .37, True))
    return sorted(found, key=lambda e: -e["confidence"])[:160]


def change_regions(before, after, tile=32, threshold=16):
    if before.size != after.size:
        return [[0, 0, *after.size]]
    a, b = (np.asarray(im.convert("RGB"), dtype=np.int16) for im in (before, after))
    changed = np.max(np.abs(a-b), axis=2) >= threshold
    height, width = changed.shape
    cells = np.pad(changed, ((0, (-height) % tile), (0, (-width) % tile)))
    cells = cells.reshape(math.ceil(height/tile), tile, math.ceil(width/tile), tile).sum(axis=(1, 3)) >= 4
    groups, _ = ndimage.label(cells, np.ones((3, 3), bool))
    boxes = [[xs.start*tile, ys.start*tile, min(width, xs.stop*tile), min(height, ys.stop*tile)]
             for ys, xs in ndimage.find_objects(groups)]
    return boxes if len(boxes) <= 48 else [[0, 0, width, height]]


def marks(image, elements):
    image = image.copy().convert("RGB")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 15)
    except OSError:
        font = ImageFont.load_default()
    occupied = []
    for e in elements:
        x, y, right, bottom = e["box"]
        color = "#5eead4" if e["clickable"] else "#fbbf24"
        draw.rectangle((x, y, max(x, right-1), max(y, bottom-1)), outline=color, width=2)
        label = str(e["id"])
        w = int(draw.textlength(label, font=font)) + 10
        for px, py in [(x, y-21), (x, y), (right-w, y), (x, bottom),
                       (right, y), (x-w, y)]:
            px = min(max(0, px), max(0, image.width-w))
            py = min(max(0, py), max(0, image.height-21))
            mark = [px, py, px+w, py+21]
            if not any(touches(mark, seen) for seen in occupied):
                break
        occupied.append(mark)
        draw.line(((px+w//2, py+10), (x, y)), fill=color, width=1)
        draw.rounded_rectangle(mark, radius=4, fill="#101827", outline=color, width=1)
        draw.text((px+5, py+2), label, fill="white", font=font)
    return image


def register_viewport(window, viewport):
    """Locate a viewport screenshot in a window. Reject weak/ambiguous matches."""
    w, h = viewport.size
    if w > window.width or h > window.height or min(w, h) < 80:
        return None
    factor = 4
    def gray(image):
        return np.asarray(image.convert("L").resize(
            tuple(max(1, size//factor) for size in image.size)), dtype=np.float32)
    full, sub = gray(window), gray(viewport)
    if sub.std() < 4:
        return None
    sub -= sub.mean()
    corr = signal.fftconvolve(full, sub[::-1, ::-1], mode="valid")
    sum_ = lambda a: np.cumsum(np.cumsum(np.pad(a, ((1, 0), (1, 0))), axis=0), axis=1)
    sh, sw = sub.shape
    def integrate(table):
        return table[sh:, sw:] - table[:-sh, sw:] - table[sh:, :-sw] + table[:-sh, :-sw]
    totals, squares = integrate(sum_(full.astype("float64"))), integrate(sum_(full.astype("float64")**2))
    corr /= np.sqrt(np.maximum(1, squares - totals**2/sub.size) * np.sum(sub**2))
    y, x = np.unravel_index(np.argmax(corr), corr.shape)
    best = corr[y, x]
    corr[max(0,y-3):y+4, max(0,x-3):x+4] = -1
    if best < .82 or best - corr.max() < .015:
        return None
    reference = np.asarray(viewport.convert("RGB"), dtype=np.int16)[::8, ::8]
    pixels = np.asarray(window.convert("RGB"), dtype=np.int16)
    options = [(float(np.abs(pixels[j:j+h:8, i:i+w:8]-reference).mean()), i, j)
               for j in range(max(0, y*factor-8), min(window.height-h, y*factor+8)+1)
               for i in range(max(0, x*factor-8), min(window.width-w, x*factor+8)+1)]
    error, x, y = min(options)
    return (x, y) if error < 13 else None
