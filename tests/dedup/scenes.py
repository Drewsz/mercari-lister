"""Invented console photos, for measuring the photo hash. No real picture is involved.

A seed is what one seller has: a table, a lamp, a console model. A `Shot` is one press of the
shutter: which unit (scratches, tint, sticker) and how it lay in front of the camera.
"""
# ruff: noqa: S311 - repeatable pictures, not secrets

import io
import math
from dataclasses import dataclass
from random import Random

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter

W, H = SIZE = (720, 960)
BODIES = ((70, 90, 160), (200, 200, 205), (40, 40, 45), (170, 40, 50), (225, 215, 190))
TABLES = ((235, 235, 235), (150, 105, 70), (90, 110, 100), (60, 60, 65))


@dataclass(frozen=True)
class Shot:
    unit: int
    dx: float = 0.0  # share of the width
    dy: float = 0.0
    turn: float = 0.0  # degrees
    zoom: float = 1.0


def other_shot(rng: Random, unit: int, looseness: float) -> Shot:
    """Another unit put down where the first one was. 1.0 = by hand: up to 6% of the picture and
    6 degrees off; 0.0 = tripod and a marked spot."""

    def off(most: float) -> float:
        return rng.uniform(-most, most) * looseness

    return Shot(unit, off(0.06), off(0.06), off(6), 1 + off(0.06))


def _noise(rng: Random, cells: tuple[int, int], size: tuple[int, int]) -> Image.Image:
    small = Image.frombytes("L", cells, rng.randbytes(cells[0] * cells[1]))
    return small.resize(size, Image.Resampling.BICUBIC)


def _grey_rgb(grey: Image.Image) -> Image.Image:
    return Image.merge("RGB", (grey, grey, grey))


def _console(seed: int, unit: int) -> Image.Image:
    """The model (from `seed`) is the same for each unit; the wear is not."""
    model, wear = Random(seed), Random(f"{seed}/{unit}")
    w, h = model.randint(330, 420), model.randint(480, 620)
    x, y = (W - w) // 2, (H - h) // 2
    red, green, blue = (c + wear.randint(-8, 8) for c in model.choice(BODIES))
    layer = Image.new("RGBA", SIZE)
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((x, y, x + w, y + h), 36, fill=(red, green, blue), outline=(20, 20, 20))
    d.rectangle((x + 40, y + 45, x + w - 40, y + h // 2 - 10), fill=(35, 38, 40))
    d.rectangle((x + 75, y + 70, x + w - 75, y + h // 2 - 35), fill=(125, 140, 95))
    cy = y + h * 7 // 10
    d.rectangle((x + 45, cy - 14, x + 129, cy + 14), fill=(25, 25, 25))
    d.rectangle((x + 73, cy - 42, x + 101, cy + 42), fill=(25, 25, 25))
    for bx, by in ((x + w - 125, cy + 22), (x + w - 65, cy - 12)):
        d.ellipse((bx - 24, by - 24, bx + 24, by + 24), fill=(150, 30, 80))
    for _ in range(wear.randint(4, 14)):  # scratches
        sx, sy = wear.randint(x, x + w), wear.randint(y, y + h)
        angle, length = wear.uniform(0, math.pi), wear.randint(15, 90)
        end = (sx + length * math.cos(angle), sy + length * math.sin(angle))
        d.line((sx, sy, *end), fill=(240, 240, 240, 160), width=wear.randint(1, 3))
    if wear.random() < 0.2:  # what is left of a sticker
        sx, sy = wear.randint(x + 20, x + w - 70), wear.randint(cy + 45, y + h - 40)
        d.rectangle((sx, sy, sx + 50, sy + 30), fill=(230, 220, 120))
    return layer


def photograph(seed: int, shot: Shot, *, plain: bool = False) -> Image.Image:
    """`plain`: a table without any pattern, so only the console tells pictures apart."""
    rng = Random(seed)
    big = (W * 3 // 2, H * 3 // 2)
    table = Image.new("RGB", big, rng.choice(TABLES))
    if not plain:
        cells = rng.choice(((6, 60), (40, 50), (12, 16)))
        table = Image.blend(table, _grey_rgb(_noise(rng, cells, big)), 0.2)
    # The table moves half as much as the console: partly the hand, partly the camera.
    left, top = W // 4 - round(shot.dx * W / 2), H // 4 - round(shot.dy * H / 2)
    picture = table.crop((left, top, left + W, top + H))

    a = math.radians(shot.turn)
    cos, sin = math.cos(a) / shot.zoom, math.sin(a) / shot.zoom
    tx, ty = W / 2 + shot.dx * W, H / 2 + shot.dy * H
    matrix = (cos, sin, W / 2 - cos * tx - sin * ty, -sin, cos, H / 2 + sin * tx - cos * ty)
    console = _console(seed, shot.unit).transform(
        SIZE, Image.Transform.AFFINE, matrix, resample=Image.Resampling.BICUBIC
    )
    shadow = console.getchannel("A").filter(ImageFilter.GaussianBlur(14))
    picture.paste((0, 0, 0), (8, 12), shadow.point([v * 45 // 100 for v in range(256)]))
    picture.paste(console, (0, 0), console)
    lamp = _noise(rng, (2, 2), SIZE).point([150 + v * 105 // 255 for v in range(256)])
    picture = ImageChops.multiply(picture, _grey_rgb(lamp))
    grain = Image.frombytes("L", SIZE, Random(f"{seed}/{shot}").randbytes(W * H))
    return Image.blend(picture, _grey_rgb(grain), 0.04)


def encode(image: Image.Image, format_: str = "JPEG", quality: int = 90) -> bytes:
    out = io.BytesIO()
    image.save(out, format_, quality=quality)
    return out.getvalue()


def reupload(image: Image.Image, rng: Random, max_cut: float) -> bytes:
    """The same picture sent again: each side cut by up to `max_cut`, made smaller, a little
    brighter or darker, and compressed harder."""
    left, top, right, bottom = (rng.uniform(0, max_cut) for _ in range(4))
    box = (round(W * left), round(H * top), round(W * (1 - right)), round(H * (1 - bottom)))
    image = image.crop(box)
    scale = rng.uniform(0.35, 1.0)
    image = image.resize((round(image.width * scale), round(image.height * scale)))
    image = ImageEnhance.Brightness(image).enhance(rng.uniform(0.92, 1.08))
    return encode(image, rng.choice(("JPEG", "WEBP")), rng.randint(40, 90))
