"""Render a PNG preview of the color roles as they look in Discord dark mode."""
from __future__ import annotations

import io
import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_PATH = Path(__file__).parent / "assets" / "fonts" / "Montserrat[wght].ttf"

SCALE = 2            # render at 2x so text stays crisp when Discord shrinks it
COLS = 3
CELL_W, CELL_H = 230, 60
GAP, PAD = 10, 16
AVATAR = 36

BG = (0x31, 0x33, 0x38)      # Discord dark chat background
CARD = (0x2B, 0x2D, 0x31)
MUTED = (0x94, 0x9B, 0xA4)


def _font(size: int, weight: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT_PATH), size * SCALE)
    f.set_variation_by_axes([weight])
    return f


@lru_cache(maxsize=4)
def render(colors: tuple[tuple[str, int], ...]) -> bytes:
    """colors: ((label, 0xRRGGBB), ...) in display order. Returns PNG bytes."""
    rows = math.ceil(len(colors) / COLS)
    w = PAD * 2 + COLS * CELL_W + (COLS - 1) * GAP
    h = PAD * 2 + rows * CELL_H + (rows - 1) * GAP
    img = Image.new("RGB", (w * SCALE, h * SCALE), BG)
    d = ImageDraw.Draw(img)
    name_font, hex_font = _font(17, 700), _font(12, 500)

    for i, (label, value) in enumerate(colors):
        rgb = ((value >> 16) & 255, (value >> 8) & 255, value & 255)
        x = PAD + (i % COLS) * (CELL_W + GAP)
        y = PAD + (i // COLS) * (CELL_H + GAP)
        s = lambda v: v * SCALE  # noqa: E731
        d.rounded_rectangle((s(x), s(y), s(x + CELL_W), s(y + CELL_H)), radius=s(8), fill=CARD)
        ax, ay = x + 12, y + (CELL_H - AVATAR) // 2
        d.ellipse((s(ax), s(ay), s(ax + AVATAR), s(ay + AVATAR)), fill=rgb)
        tx = ax + AVATAR + 12
        d.text((s(tx), s(y + 11)), label, font=name_font, fill=rgb)
        d.text((s(tx), s(y + 34)), f"#{value:06X}", font=hex_font, fill=MUTED)

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
