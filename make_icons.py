#!/usr/bin/env python3
"""One-off: render the app's watch-dial logo into PWA / apple-touch-icon PNGs (templates/).
Run with system Python (needs Pillow). Mirrors the inline SVG in templates/index.html header."""
import os
from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(__file__), "templates")
GOLD = (201, 162, 39)      # #c9a227 rim / ticks
GOLD_SOFT = (227, 194, 90) # #e3c25a hands / dot
FACE = (20, 22, 29)        # #14161d dial face
RING = (43, 47, 59)        # #2b2f3b inner ring
BG_TOP, BG_BOT = (22, 24, 31), (12, 13, 17)   # app dark background


def make(size):
    SS = 4                                     # supersample for smooth edges
    S = size * SS
    img = Image.new("RGB", (S, S), BG_TOP)
    px = img.load()
    for y in range(S):                         # vertical dark gradient
        t = y / (S - 1)
        row = tuple(round(BG_TOP[i] + (BG_BOT[i] - BG_TOP[i]) * t) for i in range(3))
        for x in range(S):
            px[x, y] = row
    d = ImageDraw.Draw(img)

    sf = (S * 0.80) / 40.0                      # map the 40-unit SVG box to 80% of the icon
    off = (S - 40 * sf) / 2.0
    T = lambda x, y: (off + x * sf, off + y * sf)
    R = lambda r: r * sf

    def circle(cx, cy, r, fill=None, outline=None, width=1):
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline,
                  width=max(1, int(round(width))))

    def rline(p0, p1, color, w):               # line with round caps
        d.line([p0, p1], fill=color, width=max(1, int(round(w))))
        rr = w / 2.0
        for p in (p0, p1):
            d.ellipse([p[0] - rr, p[1] - rr, p[0] + rr, p[1] + rr], fill=color)

    cx, cy = T(20, 20)
    circle(cx, cy, R(18), fill=FACE)
    circle(cx, cy, R(18), outline=GOLD, width=R(1.4))
    circle(cx, cy, R(13.5), outline=RING, width=R(1.0))
    for a, b in [((20, 6.5), (20, 9.5)), ((33.5, 20), (30.5, 20)),
                 ((20, 33.5), (20, 30.5)), ((6.5, 20), (9.5, 20))]:
        rline(T(*a), T(*b), GOLD, R(1.4))       # hour ticks
    rline(T(20, 20), T(20, 11.5), GOLD_SOFT, R(1.6))   # hour hand
    rline(T(20, 20), T(26, 22.5), GOLD_SOFT, R(1.6))   # minute hand
    circle(cx, cy, R(1.6), fill=GOLD_SOFT)      # center dot

    return img.resize((size, size), Image.LANCZOS)


for s in (180, 192, 512):
    make(s).save(os.path.join(OUT, f"icon-{s}.png"), "PNG")
    print("wrote", f"icon-{s}.png")
