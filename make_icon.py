#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate app icons assets/pcmon.ico and assets/pcmon.png (dark background + orange gauge + green status dot)."""
import math
import os

from PIL import Image, ImageDraw, ImageFilter

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "assets")
os.makedirs(OUT, exist_ok=True)

SS = 4  # Supersampling factor
S = 256 * SS


def sc(v):
    return int(round(v * SS))


img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# Rounded dark background
d.rounded_rectangle([sc(6), sc(6), sc(250), sc(250)], radius=sc(54), fill=(19, 22, 30, 255))

# Subtle inner highlight stroke
glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
gd = ImageDraw.Draw(glow)
gd.rounded_rectangle([sc(8), sc(8), sc(248), sc(248)], radius=sc(52), outline=(255, 140, 26, 120), width=sc(6))
glow = glow.filter(ImageFilter.GaussianBlur(sc(3)))
img = Image.alpha_composite(img, glow)
d = ImageDraw.Draw(img)

cx, cy, r = 128, 134, 76
# Gauge track (dark)
d.arc([sc(cx - r), sc(cy - r), sc(cx + r), sc(cy + r)], start=150, end=390, fill=(42, 47, 58, 255), width=sc(22))
# Orange progress arc (~2/3)
d.arc([sc(cx - r), sc(cy - r), sc(cx + r), sc(cy + r)], start=150, end=310, fill=(255, 140, 26, 255), width=sc(22))
# Rounded arc end caps
for ang in (150, 310):
    a = math.radians(ang)
    px, py = cx + r * math.cos(a), cy + r * math.sin(a)
    d.ellipse([sc(px - 11), sc(py - 11), sc(px + 11), sc(py + 11)], fill=(255, 140, 26, 255))
# Recolor the start cap dark to cover the seam
a = math.radians(150)
px, py = cx + r * math.cos(a), cy + r * math.sin(a)
d.ellipse([sc(px - 11), sc(py - 11), sc(px + 11), sc(py + 11)], fill=(42, 47, 58, 255))

# Needle
na = math.radians(232)
nx, ny = cx + 56 * math.cos(na), cy + 56 * math.sin(na)
d.line([sc(cx), sc(cy), sc(nx), sc(ny)], fill=(255, 226, 196, 255), width=sc(11))
d.ellipse([sc(nx - 7), sc(ny - 7), sc(nx + 7), sc(ny + 7)], fill=(255, 226, 196, 255))
# Hub
d.ellipse([sc(cx - 17), sc(cy - 17), sc(cx + 17), sc(cy + 17)], fill=(255, 140, 26, 255))
d.ellipse([sc(cx - 8), sc(cy - 8), sc(cx + 8), sc(cy + 8)], fill=(19, 22, 30, 255))

# Green status LED at bottom right
d.ellipse([sc(186), sc(186), sc(226), sc(226)], fill=(14, 16, 20, 255))
d.ellipse([sc(192), sc(192), sc(220), sc(220)], fill=(74, 222, 128, 255))

img = img.resize((256, 256), Image.LANCZOS)
img.save(os.path.join(OUT, "pcmon.png"))
img.save(os.path.join(OUT, "pcmon.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("icon written:", os.path.join(OUT, "pcmon.ico"), os.path.join(OUT, "pcmon.png"))
