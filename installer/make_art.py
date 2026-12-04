# Echo - free game capture for Windows. https://github.com/Echocapture/echo
# Copyright (C) 2026 Echocapture and contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version. It comes WITHOUT ANY WARRANTY; see the
# LICENSE file for details.

"""Draws the installer artwork in Echo's style. Run from this folder: python make_art.py"""
import importlib.util
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("echo_app", HERE.parent / "echo.py")
echo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(echo)
font = echo.ui_font

OUT = HERE / "art"
OUT.mkdir(exist_ok=True)
BASE = (9, 10, 14)
SCALES = (1.0, 1.25, 1.5, 2.0, 2.5)


def vgradient(w, h, top, bottom):
    col = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        col.putpixel((0, y), tuple(int(a + (b - a) * t) for a, b in zip(top, bottom)))
    return col.resize((w, h)).convert("RGBA")


def rings(size, cx, cy, radii, width, alphas, ss=4):
    """Anti-aliased concentric rings on a transparent layer."""
    w, h = size
    big = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    for r, a in zip(radii, alphas):
        R = r * ss
        d.ellipse((cx * ss - R, cy * ss - R, cx * ss + R, cy * ss + R),
                  outline=(255, 255, 255, a), width=max(1, int(width * ss)))
    return big.resize((w, h), Image.LANCZOS)


def disc(dia, color):
    ss = 4
    big = Image.new("RGBA", (dia * ss, dia * ss), (0, 0, 0, 0))
    ImageDraw.Draw(big).ellipse((0, 0, dia * ss - 1, dia * ss - 1), fill=color)
    return big.resize((dia, dia), Image.LANCZOS)


def glow(dia, strength=110):
    pad = dia
    im = Image.new("RGBA", (dia + 2 * pad,) * 2, (0, 0, 0, 0))
    ImageDraw.Draw(im).ellipse((pad, pad, pad + dia, pad + dia), fill=(255, 255, 255, strength))
    return im.filter(ImageFilter.GaussianBlur(dia * 0.45))


def banner(k):
    """Tall image on the Welcome and Finish pages: the glowing Echo button with rings."""
    w, h = round(164 * k), round(314 * k)
    img = vgradient(w, h, (14, 15, 21), (5, 6, 9))
    cx, cy = w / 2, h * 0.40
    dia = int(58 * k)
    img.alpha_composite(rings((w, h), cx, cy, [r * k for r in (44, 62, 82, 104)], 2.2 * k, (150, 95, 55, 28)))
    g = glow(dia, 120)
    img.alpha_composite(g, (int(cx - g.width / 2), int(cy - g.height / 2)))
    img.alpha_composite(disc(dia, (255, 255, 255, 255)), (int(cx - dia / 2), int(cy - dia / 2)))
    inner = int(dia * 0.36)
    img.alpha_composite(disc(inner, (12, 13, 18, 255)), (int(cx - inner / 2), int(cy - inner / 2)))
    d = ImageDraw.Draw(img, "RGBA")
    d.text((cx, h * 0.735), "Echo", font=font("semibold", 30 * k), fill=(255, 255, 255, 250), anchor="ms")
    d.text((cx, h * 0.735 + 22 * k), "Save it after it happens.", font=font("regular", 10.5 * k),
           fill=(255, 255, 255, 140), anchor="ms")
    # fade the bottom and right edges out, so the art melts into the page background
    mask = Image.new("L", (w, h), 255)
    md = ImageDraw.Draw(mask)
    for y in range(int(h * 0.82), h):
        md.line((0, y, w, y), fill=int(255 * (1 - (y - h * 0.82) / (h * 0.18)) ** 1.5))
    edge = Image.new("L", (w, h), 255)
    ed = ImageDraw.Draw(edge)
    for x in range(int(w * 0.88), w):
        ed.line((x, 0, x, h), fill=int(255 * (1 - (x - w * 0.88) / (w * 0.12))))
    img.putalpha(ImageChops.multiply(mask, edge))
    return img


def background(w, h):
    """Background behind every page: near-black with a soft glow and faint echo rings."""
    img = vgradient(w, h, (13, 14, 19), (7, 8, 11))
    g = glow(int(w * 0.5), 22)
    img.alpha_composite(g, (int(w * 0.95 - g.width / 2), int(h * 1.05 - g.height / 2)))
    cx, cy = w * 0.95, h * 1.05
    img.alpha_composite(rings((w, h), cx, cy, [w * f for f in (0.16, 0.26, 0.38, 0.52, 0.68)],
                              w * 0.0035, (26, 20, 15, 11, 8)))
    return img.convert("RGB")


def small_icon(k):
    s = round(58 * k)
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ic = echo.echo_icon(round(52 * k))
    im.alpha_composite(ic, ((s - ic.width) // 2, (s - ic.height) // 2))
    return im


if __name__ == "__main__":
    names = []
    for k in SCALES:
        tag = str(int(k * 100))
        banner(k).save(OUT / f"banner_{tag}.png")
        small_icon(k).save(OUT / f"icon_{tag}.png")
        names.append(tag)
    background(1600, 1200).save(OUT / "background.png")
    print("scales:", ", ".join(names))
