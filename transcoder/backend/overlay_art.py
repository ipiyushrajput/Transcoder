"""Draws overlay art with Pillow: every still part of an overlay becomes a picture at the size
it is shown, so FFmpeg only has to place it. VOD and Live use the same pictures.

Geometry is Instream-Overlay's (backend/app/codecs.py): fractions of the frame, title-safe
margins for corner graphics.
"""
import io
import math
from functools import lru_cache
from pathlib import Path
from typing import Tuple

from PIL import Image, ImageDraw, ImageFont

import overlays

ART = Path(__file__).resolve().parent / "art"
Image.MAX_IMAGE_PIXELS = 4096 * 4096
MARGIN_X, MARGIN_Y = 0.04, 0.05
TICKER_H = 0.075
CLOCK_PLATE = (600, 200)       # the clock is drawn at this size, then scaled
RGBA = "RGBA"


@lru_cache(maxsize=64)
def font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(ART / "fonts" / ("Poppins-700.ttf" if bold else "Poppins-500.ttf")), max(6, size))


@lru_cache(maxsize=2048)
def _has_glyph(ch: str) -> bool:
    f = font(32, False)
    return bytes(f.getmask(ch)) != bytes(f.getmask("\uffff")) or f.getlength(ch) != f.getlength("\uffff")


def supported_text(text: str) -> bool:
    return all(ch.isspace() or (ch.isprintable() and _has_glyph(ch)) for ch in text)


def even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def builtin(overlay_type: str) -> Path:
    return ART / "defaults" / f"{overlay_type}.png"


def load(path) -> Image.Image:
    with Image.open(path) as im:
        return im.convert(RGBA)


# ------------------------------------------------------------------------ layouts ---
def layout_planes(overlay_type: str, art: Image.Image, w: int, h: int):
    """(bottom, top): the art flattened on black, shown behind the video while it moves, and
    for bands the art itself, shown over the video's edges once it has settled."""
    a = art.resize((w, h), Image.LANCZOS)
    bottom = Image.new("RGB", (w, h), "black")
    bottom.paste(a, (0, 0), a)
    return bottom, (None if overlay_type in overlays.ART_BEHIND else a)


# ----------------------------------------------------------------- corner graphics ---
def corner_position(corner: str, w: int, h: int, iw: int, ih: int) -> Tuple[int, int]:
    mx, my = round(w * MARGIN_X), round(h * MARGIN_Y)
    return (w - iw - mx if corner.endswith("right") else mx), (my if corner.startswith("top") else h - ih - my)


def image_layer(item: dict, art: Image.Image, w: int, h: int):
    """(picture, x, y, anchor) of a logo, QR code or lower third on a w x h frame."""
    o = overlays.options_of(item)
    if item["type"] == "lower_third":
        im = _lower_third(art, o, w)
        return im, round(w * 0.05), h - round(h * 0.09) - im.height, "bottom_left"
    if item["type"] == "qr" and not item.get("asset_id"):
        art = qr_image(o["url"].strip())
    ih = even(h * float(o["size"]))
    iw = even(art.width * ih / art.height)
    limit = even(w * 0.5)
    if iw > limit:                                    # a very wide logo
        iw, ih = limit, even(art.height * limit / art.width)
    im = art.resize((iw, ih), Image.NEAREST if item["type"] == "qr" and not item.get("asset_id") else Image.LANCZOS)
    opacity = float(o.get("opacity", 1.0))
    if opacity < 0.999:
        im.putalpha(im.getchannel("A").point(lambda v: round(v * opacity)))
    x, y = corner_position(o["corner"], w, h, iw, ih)
    return im, x, y, o["corner"]


def qr_image(url: str) -> Image.Image:
    import segno
    buf = io.BytesIO()
    segno.make(url, error="m", micro=False).save(buf, kind="png", scale=10, border=3)
    return Image.open(buf).convert(RGBA)


def _fit(text: str, size: int, room: int, bold: bool) -> ImageFont.FreeTypeFont:
    f = font(size, bold)
    length = f.getlength(text)
    return f if length <= room or not length else font(int(size * room / length), bold)


def _lower_third(art: Image.Image, o: dict, w: int) -> Image.Image:
    pw = even(w * 0.46)
    ph = even(pw / 4)
    im = art.resize((pw, ph), Image.LANCZOS)
    d = ImageDraw.Draw(im)
    pad = round(ph * 0.22)
    room = pw - pad - round(ph * 0.25)
    title, sub = o["title"].strip(), o["subtitle"].strip()
    f = _fit(title, round(ph * (0.30 if sub else 0.36)), room, True)
    d.text((pad, ph * (0.34 if sub else 0.5)), title, font=f, fill="white", anchor="lm")
    if sub:
        d.text((pad, ph * 0.70), sub, font=_fit(sub, round(ph * 0.20), room, False), fill="#DDE2F7", anchor="lm")
    return im


# -------------------------------------------------------------------------- ticker ---
def ticker_images(item: dict, art: Image.Image, w: int, h: int, max_width: int = 0):
    """(bar, text strip): the strip is as tall as the bar, with the text centred in it."""
    text = " ".join(overlays.options_of(item)["text"].split())
    bh = even(h * TICKER_H)
    bar = art.resize((w, bh), Image.LANCZOS)
    f = font(round(bh * 0.46), False)
    sep = "      •      "
    limit = max_width or 12288
    repeats = 3
    while repeats > 1 and f.getlength(sep.join([text] * repeats)) > limit - 8:
        repeats -= 1
    line = sep.join([text] * repeats)
    f = _fit(line, f.size, limit - 8, False)
    strip = Image.new(RGBA, (even(math.ceil(f.getlength(line)) + 4), bh), (255, 255, 255, 0))
    ImageDraw.Draw(strip).text((0, bh / 2), line, font=f, fill="white", anchor="lm")
    return bar, strip


# --------------------------------------------------------------------------- clock ---
def clock_plate(art: Image.Image) -> Image.Image:
    return art.resize(CLOCK_PLATE, Image.LANCZOS)


def clock_box(item: dict, w: int, h: int) -> Tuple[int, int, int, int]:
    o = overlays.options_of(item)
    bh = even(h * float(o["size"]))
    bw = even(bh * CLOCK_PLATE[0] / CLOCK_PLATE[1])
    x, y = corner_position(o["corner"], w, h, bw, bh)
    return x, y, bw, bh


def clock_text(mode: str, base: float) -> str:
    """drawtext text for a clock whose picture time t means Unix-style second base + t, or a
    countdown that reaches zero at t = base."""
    if mode == "countdown":
        r = f"({base:.3f}-t)"
        return (f"%{{eif:max(0,floor({r}/60)):d:2}}:%{{eif:max(0,mod(floor({r}),60)):d:2}}")
    return f"%{{pts:gmtime:{base:.3f}:%H\\:%M}}"
