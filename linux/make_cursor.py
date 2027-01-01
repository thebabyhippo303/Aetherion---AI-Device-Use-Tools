#!/usr/bin/env python3
# Copyright (c) 2026-2027 The Nimbus Project.
# SPDX-License-Identifier: AGPL-3.0-only
"""Generate the Aetherion Orb pointer theme at native Xcursor sizes."""

from pathlib import Path
import subprocess
import tempfile

from PIL import Image, ImageDraw, ImageFilter

ROOT = Path.home() / ".local/share/icons/AetherionOrb"
PURPLE = "#a855f7"
LAVENDER = "#d8b4fe"
SIZES = (24, 32, 40, 48, 64, 80, 96)
SHAPES = {
    "left_ptr": ((.19, .15), [
        (.19,.15), (.74,.52), (.53,.54), (.67,.76),
        (.56,.83), (.42,.61), (.29,.77),
    ]),
    "xterm": ((.50,.50), [
        (.31,.20), (.69,.20), (.69,.27), (.55,.27), (.55,.73),
        (.69,.73), (.69,.80), (.31,.80), (.31,.73), (.45,.73), (.45,.27), (.31,.27),
    ]),
    "hand2": ((.37,.16), [
        (.37,.16), (.45,.16), (.50,.22), (.50,.43), (.57,.40), (.75,.48),
        (.80,.54), (.77,.67), (.66,.82), (.44,.82), (.25,.57), (.25,.50),
        (.31,.47), (.37,.53),
    ]),
}


def render(size, shape):
    canvas = size * 4
    points = [(round(x * canvas), round(y * canvas)) for x, y in shape]
    halo = Image.new("L", (canvas, canvas))
    draw = ImageDraw.Draw(halo)
    draw.polygon(points, fill=175)
    draw.line(points + points[:1], fill=195, width=round(canvas * .10), joint="curve")
    halo = halo.filter(ImageFilter.GaussianBlur(canvas * .065))
    image = Image.new("RGBA", halo.size, PURPLE)
    image.putalpha(halo)
    front = Image.new("RGBA", halo.size)
    draw = ImageDraw.Draw(front)
    draw.polygon(points, fill=PURPLE)
    draw.line(points + points[:1], fill=LAVENDER, width=max(4, round(canvas * .034)), joint="curve")
    image.alpha_composite(front)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def main():
    directory = ROOT / "cursors"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=ROOT) as tmp:
        work = Path(tmp)
        for name, ((hx, hy), shape) in SHAPES.items():
            lines = []
            for size in SIZES:
                png = work / f"{name}-{size}.png"
                render(size, shape).save(png)
                lines.append(f"{size} {round(hx*size)} {round(hy*size)} {png}\n")
            cfg = work / "cursor.in"
            cfg.write_text("".join(lines))
            subprocess.run(["xcursorgen", str(cfg), str(work / name)], check=True)
            (work / name).replace(directory / name)
    for source, aliases in {
        "left_ptr": ["arrow", "default", "top_left_arrow"],
        "xterm": ["ibeam", "text"],
        "hand2": ["hand", "pointer", "hand1"],
    }.items():
        for alias in aliases:
            dest = directory / alias
            dest.unlink(missing_ok=True)
            dest.symlink_to(source)
    (ROOT / "index.theme").write_text(
        "[Icon Theme]\nName=Aetherion Orb\nComment=Soft violet glow during Aetherion agent input\nInherits=Yaru\n"
    )
    print(ROOT)


if __name__ == "__main__":
    main()
