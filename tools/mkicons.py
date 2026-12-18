#!/usr/bin/env python3
"""Generate the Composer Pro device icons for the NovaStar H2 driver.

Draws a simple video-wall glyph: a dark bezel holding a 3 x 3 grid of panels, with one
picture (a diagonal gradient) spanning all panels, the way a processor spreads one image
across a wall. The layout is drawn pixel by pixel for each size so the 16 px icon stays crisp.

Output (Control4 requires 96 DPI for both):
    src/www/icons/device_sm.png   16 x 16
    src/www/icons/device_lg.png   32 x 32

Usage:
    python tools/mkicons.py [output_dir]

Requires Pillow. The PNGs are committed, so this only needs to run when the artwork changes.
"""

import os
import sys

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "src", "www", "icons")

BEZEL = (30, 41, 59, 255)        # slate, also used for the seams between panels
TOP_LEFT = (103, 214, 255)       # picture gradient start (cyan)
BOTTOM_RIGHT = (49, 84, 214)     # picture gradient end (blue)

# Per-size geometry: bezel thickness, panel size, seam width, rows/cols, top offset, corner radius.
LAYOUTS = {
    16: {"border": 1, "tile_w": 4, "tile_h": 3, "seam": 1, "cols": 3, "rows": 3, "top": 2, "radius": 1,
         "bevel": False},
    32: {"border": 2, "tile_w": 8, "tile_h": 6, "seam": 2, "cols": 3, "rows": 3, "top": 3, "radius": 3,
         "bevel": True},
}


def _lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _lighten(rgb, amount):
    return tuple(min(255, int(round(c + (255 - c) * amount))) for c in rgb)


def _inside_rounded(x, y, x0, y0, x1, y1, r):
    """True when pixel (x, y) lies inside the rectangle [x0..x1] x [y0..y1] with corner radius r."""
    if r <= 0:
        return True
    cx = x0 + r if x < x0 + r else (x1 - r if x > x1 - r else x)
    cy = y0 + r if y < y0 + r else (y1 - r if y > y1 - r else y)
    dx, dy = x - cx, y - cy
    # +0.25 keeps the curve slightly fuller; with r = 1 it drops exactly the corner pixel.
    return dx * dx + dy * dy <= (r + 0.25) * (r + 0.25)


def draw(size):
    lay = LAYOUTS[size]
    border, tw, th, seam = lay["border"], lay["tile_w"], lay["tile_h"], lay["seam"]
    cols, rows = lay["cols"], lay["rows"]

    inner_w = cols * tw + (cols - 1) * seam
    inner_h = rows * th + (rows - 1) * seam
    frame_w = inner_w + 2 * border
    frame_h = inner_h + 2 * border
    fx0 = (size - frame_w) // 2
    fy0 = lay["top"]
    fx1, fy1 = fx0 + frame_w - 1, fy0 + frame_h - 1
    ix0, iy0 = fx0 + border, fy0 + border

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = img.load()

    for y in range(fy0, fy1 + 1):
        for x in range(fx0, fx1 + 1):
            if not _inside_rounded(x, y, fx0, fy0, fx1, fy1, lay["radius"]):
                continue
            px[x, y] = BEZEL

    # Panels: one gradient across the whole inner area, cut by the seams.
    for r in range(rows):
        for c in range(cols):
            tx0 = ix0 + c * (tw + seam)
            ty0 = iy0 + r * (th + seam)
            for y in range(ty0, ty0 + th):
                for x in range(tx0, tx0 + tw):
                    t = ((x - ix0) / float(inner_w - 1) + (y - iy0) / float(inner_h - 1)) / 2.0
                    rgb = _lerp(TOP_LEFT, BOTTOM_RIGHT, t)
                    if lay["bevel"] and (y == ty0 or x == tx0):
                        rgb = _lighten(rgb, 0.22)   # a light top/left edge separates the panels
                    px[x, y] = rgb + (255,)
    return img


def main(argv):
    out_dir = argv[1] if len(argv) > 1 else DEFAULT_OUT
    os.makedirs(out_dir, exist_ok=True)
    for size, name in ((16, "device_sm.png"), (32, "device_lg.png")):
        path = os.path.join(out_dir, name)
        draw(size).save(path, format="PNG", dpi=(96, 96), optimize=True)
        print("wrote %s (%dx%d @ 96 DPI)" % (path, size, size))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
