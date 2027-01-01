# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""A local closed loop: keep a visual feature at a target position by tapping two keys.

The model is seconds slow; this loop runs in the driver on every fresh frame (tens of milliseconds).
The rule is deliberately simple and general: inside a band of the window, find the pixels that look
like a sample point (same colour within a tolerance), take their horizontal centre, and compare it
with a target. Too far left -> tap the left key; too far right -> tap the right key, longer the
larger the error. Use it for "stay on the road", "keep the cursor on the bar", "follow the lane".
No input is sent from this module; it only measures and decides.
"""

from PIL import Image, ImageChops

COLUMNS, ROWS = 96, 12


def validate(spec, width, height):
    def box(name, value):
        if (not isinstance(value, (list, tuple)) or len(value) != 4 or any(type(v) is not int for v in value)
                or not (0 <= value[0] < value[2] <= width and 0 <= value[1] < value[3] <= height)):
            raise ValueError(f"track.{name} must be [left, top, right, bottom] inside the {width}x{height} frame")
    box("region", spec.get("region"))
    box("sample", spec.get("sample"))
    for key in ("left_key", "right_key"):
        if not isinstance(spec.get(key), str) or not spec[key].strip() or "+" in spec[key] or " " in spec[key].strip():
            raise ValueError(f"track.{key} must be one key name")
    if spec.get("measure", "colour") not in ("colour", "edges"):
        raise ValueError("track.measure must be 'colour' or 'edges'")
    stuck = spec.get("stuck")
    if stuck is not None:
        if (not isinstance(stuck, dict) or not isinstance(stuck.get("keys"), list) or not 1 <= len(stuck["keys"]) <= 4
                or any(not isinstance(k, str) or not k.strip() for k in stuck["keys"])):
            raise ValueError("track.stuck needs keys: 1-4 key names to hold while recovering")
        if type(stuck.get("still_ms", 1500)) is not int or not 300 <= stuck.get("still_ms", 1500) <= 10000:
            raise ValueError("track.stuck.still_ms must be between 300 and 10000")
        if type(stuck.get("hold_ms", 1200)) is not int or not 100 <= stuck.get("hold_ms", 1200) <= 5000:
            raise ValueError("track.stuck.hold_ms must be between 100 and 5000")
    limits = {"edge_threshold": (0.01, 0.9), "max_coverage": (0.1, 1.0), "tolerance": (0.01, 0.6), "target": (0.0, 1.0), "deadband": (0.0, 0.5), "gain": (0.1, 20.0),
              "ease_above": (0.0, 1.0), "min_coverage": (0.0, 0.9)}
    for key, (low, high) in limits.items():
        if key in spec and (not isinstance(spec[key], (int, float)) or not low <= spec[key] <= high):
            raise ValueError(f"track.{key} must be between {low} and {high}")
    if "period_ms" in spec and (type(spec["period_ms"]) is not int or not 20 <= spec["period_ms"] <= 500):
        raise ValueError("track.period_ms must be between 20 and 500")
    ease = spec.get("ease_keys", [])
    if not isinstance(ease, list) or len(ease) > 4 or any(not isinstance(k, str) or not k.strip() for k in ease):
        raise ValueError("track.ease_keys takes up to 4 key names")
    return spec


def mask_columns(image, spec):
    """Per-column share (0-1) of pixels in the band that match the sample colour, and that colour."""
    patch = image.crop(tuple(spec["sample"])).convert("RGB").resize((1, 1), Image.Resampling.BOX)
    colour = patch.getpixel((0, 0))
    band = image.crop(tuple(spec["region"])).convert("RGB").resize((COLUMNS, ROWS), Image.Resampling.BOX)
    r, g, b = ImageChops.difference(band, Image.new("RGB", band.size, colour)).split()
    distance = ImageChops.lighter(ImageChops.lighter(r, g), b)
    limit = int(spec.get("tolerance", 0.12) * 255)
    hit = distance.point(lambda v: 255 if v <= limit else 0)
    columns = hit.resize((COLUMNS, 1), Image.Resampling.BOX)
    return [v / 255 for v in columns.tobytes()], colour, hit


def edge_span(image, spec):
    """Walk outward from the sample's column until the brightness steps: the two edges of the lane the
    sample sits in. Works where the lane and its surroundings share a colour but are divided by a line,
    a kerb or a shadow. Use a thin band so a slanted edge is not smeared."""
    left, top, right, bottom = spec["region"]
    band = image.crop((left, top, right, bottom)).convert("L").resize((COLUMNS, 1), Image.Resampling.BOX)
    profile = list(band.tobytes())
    smooth = [(profile[max(0, i - 1)] + profile[i] + profile[min(COLUMNS - 1, i + 1)]) / 3 for i in range(COLUMNS)]
    limit = spec.get("edge_threshold", 0.06) * 255
    sample_x = (spec["sample"][0] + spec["sample"][2]) / 2
    start = min(COLUMNS - 2, max(1, int((sample_x - left) / (right - left) * COLUMNS)))
    base = smooth[start]
    lo = next((i for i in range(start, 0, -1) if abs(smooth[i - 1] - base) > limit), 0)
    hi = next((i for i in range(start, COLUMNS - 1) if abs(smooth[i + 1] - base) > limit), COLUMNS - 1)
    hit = Image.new("L", (COLUMNS, ROWS), 0)
    hit.paste(255, (lo, 0, hi + 1, ROWS))
    return lo, hi, hit


def measure(image, spec):
    """Where the feature sits across the band: position 0 (left) to 1 (right), and how much of the band it fills.
    A reading that fills almost the whole band is blind, not centred, and gives no position."""
    if spec.get("measure", "colour") == "edges":
        lo, hi, hit = edge_span(image, spec)
        coverage = (hi - lo + 1) / COLUMNS
        if coverage > spec.get("max_coverage", 0.92) or coverage < spec.get("min_coverage", 0.04):
            return {"position": None, "coverage": round(coverage, 3), "error": None, "edges": [lo, hi]}, hit
        position = (lo + hi + 1) / 2 / COLUMNS
        return {"position": round(position, 3), "coverage": round(coverage, 3),
                "error": round(position - spec.get("target", 0.5), 3), "edges": [lo, hi]}, hit
    columns, colour, hit = mask_columns(image, spec)
    total = sum(columns)
    coverage = total / COLUMNS
    if coverage < spec.get("min_coverage", 0.04) or coverage > spec.get("max_coverage", 0.92):
        return {"position": None, "coverage": round(coverage, 3), "error": None, "colour": list(colour)}, hit
    position = sum((i + 0.5) * v for i, v in enumerate(columns)) / total / COLUMNS
    return {"position": round(position, 3), "coverage": round(coverage, 3),
            "error": round(position - spec.get("target", 0.5), 3), "colour": list(colour)}, hit


def decide(reading, spec):
    """Which key to tap and for what share of the period (0-1); whether to ease off the ease_keys."""
    error = reading["error"]
    if error is None:
        return None, 0.0, True        # nothing to follow: no steering, and lift off
    size = abs(error)
    ease = "ease_above" in spec and size > spec["ease_above"]
    if size <= spec.get("deadband", 0.05):
        return None, 0.0, ease
    duty = min(1.0, spec.get("gain", 3.0) * (size - spec.get("deadband", 0.05)))
    return (spec["right_key"] if error > 0 else spec["left_key"]), duty, ease


def frozen(previous, image, spec):
    """Signature of the band, and whether it is unchanged from the previous one (the scene stopped moving)."""
    now = image.crop(tuple(spec["region"])).convert("L").resize((48, 8), Image.Resampling.BOX)
    if previous is None:
        return now, False
    diff = ImageChops.difference(previous, now)
    return now, sum(diff.tobytes()) / (48 * 8 * 255) < 0.006


def picture(image, spec, hit):
    """The band with matching pixels tinted green, the centre found (red) and the target (white): for tuning."""
    band = image.crop(tuple(spec["region"])).convert("RGB")
    band.thumbnail((960, 960))
    overlay = Image.composite(Image.new("RGB", band.size, (0, 255, 0)), band,
                              hit.resize(band.size, Image.Resampling.NEAREST).point(lambda v: 110 if v else 0))
    reading, _ = measure(image, spec)
    for share, colour in ((spec.get("target", 0.5), (255, 255, 255)), (reading["position"], (255, 0, 0))):
        if share is not None:
            x = min(band.width - 2, max(0, int(share * band.width)))
            overlay.paste(colour, (x, 0, x + 2, band.height))
    return overlay
