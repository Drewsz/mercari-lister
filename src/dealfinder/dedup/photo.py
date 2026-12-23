"""A perceptual hash for first photos.

The picture is shrunk to 64x64 cells of brightness. For each cell the hash says whether brightness
clearly rises, clearly falls or stays level towards the cell 4 to the right, and the same 4 down:
an outline sketch, with no brightness, colour or readable text left in it.

A crop moves every outline, so comparing first looks for the crop (0 to 6% off each side, in
either direction) that fits best, and then counts the cells that still disagree.

Share of pairs that match, measured on 400 invented scenes (tests/dedup/measure_photo_hash.py):

    limit                                               0.10   0.12   0.14
    same picture re-encoded, resized, brightness        98%   100%   100%
    ... and up to 3% cut off each side                  48%    79%    95%
    ... and up to 5%                                    38%    66%    90%
    another unit, put down again by hand                 0%     1%     4%
    another unit, half as far from the first one's spot  4%    11%    26%
    another unit, fixed camera and marked spot          89%    94%    98%
    another scene                                        0%     0%     0%

0.14, because a match only marks the alert as a possible relist and never holds it back: a wrong
mark costs a glance, a missed one leaves a repeat unmarked. The last but one row is a real limit:
two units that differ only in scratches look the same at this size. The drawings are simpler than
photographs, so check the limit again on recorded ones.
"""

import base64
import binascii
import io
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from operator import itemgetter

from PIL import Image, ImageOps

MAX_PIXELS = 40_000_000  # checked before decoding, against decompression bombs
FORMATS = ("JPEG", "PNG", "WEBP", "GIF")  # what contracts.models.Photo allows
MAX_DIFFERENCE = 0.14
MIN_MARKS = 200  # fewer rising or falling cells: a blank picture, evidence of nothing

_VERSION = "o1:"  # change it with the algorithm; hashes of two versions never match
_CELLS = 64
_SPAN = 4
_SHORT = _CELLS - _SPAN  # cells along the direction of the comparison
_SIZE = _CELLS * _SHORT
_MIN_STEP = 5  # smaller steps, out of 255, count as level: noise
_CUTS = [(a / 100, b / 100) for a in range(7) for b in range(7)]
_NUDGES = [(a / 200, b / 200) for a in (-1, 0, 1) for b in (-1, 0, 1)]

Cut = tuple[float, float]  # shares taken off the two ends of one axis


def hash_photo(content: bytes) -> str:
    """ValueError if the bytes are not a complete image of a sane size."""
    try:
        with Image.open(io.BytesIO(content), formats=FORMATS) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ValueError("too many pixels")
            image.draft("RGB", (512, 512))  # lets the JPEG decoder skip detail we do not need
            upright = ImageOps.exif_transpose(image).convert("RGBA")
        white = Image.new("RGBA", upright.size, "white")
        grey = Image.alpha_composite(white, upright).convert("L")
        cells = grey.resize((_CELLS, _CELLS), Image.Resampling.BOX).tobytes()
    except Exception as e:  # on hostile bytes Pillow raises nearly anything, not only OSError
        raise ValueError(f"not a usable image ({type(e).__name__})") from None

    def steps(width: int, height: int, ahead: int) -> bytes:
        starts = (y * _CELLS + x for y in range(height) for x in range(width))
        return bytes(_step(cells[i + ahead] - cells[i]) for i in starts)

    marks = steps(_SHORT, _CELLS, _SPAN) + steps(_CELLS, _SHORT, _SPAN * _CELLS)
    return _VERSION + base64.b64encode(zlib.compress(marks, 9)).decode()


def _step(difference: int) -> int:
    """0 level, 1 rising, 2 falling: opposite steps differ in two bits, the others in one."""
    return 0 if abs(difference) < _MIN_STEP else 1 if difference > 0 else 2


def same_photo(a: str | None, b: str | None) -> bool:
    return photo_difference(a, b) <= MAX_DIFFERENCE


def photo_difference(a: str | None, b: str | None) -> float:
    """0.0 = the same outlines, 1.0 = nothing in common, or nothing to compare."""
    x, y = _read(a), _read(b)
    if x is None or y is None:
        return 1.0
    return min(_difference_if_cropped(x, y), _difference_if_cropped(y, x))


@dataclass(frozen=True)
class _Outlines:
    across: tuple[bytes, ...]  # _CELLS rows of _SHORT steps to the right
    down: tuple[bytes, ...]  # _SHORT rows of _CELLS steps down


@lru_cache(maxsize=256)
def _read(photo_hash: str | None) -> _Outlines | None:
    """None for a missing or blank picture, and for a hash that we did not make."""
    if photo_hash is None or not photo_hash.startswith(_VERSION):
        return None
    try:
        packed = base64.b64decode(photo_hash.removeprefix(_VERSION), validate=True)
        marks = zlib.decompressobj().decompress(packed, 2 * _SIZE + 1)
    except (binascii.Error, ValueError, zlib.error):
        return None
    if len(marks) != 2 * _SIZE or len(marks) - marks.count(0) < MIN_MARKS:
        return None
    return _Outlines(
        across=tuple(marks[i : i + _SHORT] for i in range(0, _SIZE, _SHORT)),
        down=tuple(marks[i : i + _CELLS] for i in range(_SIZE, 2 * _SIZE, _CELLS)),
    )


def _difference_if_cropped(whole: _Outlines, part: _Outlines) -> float:
    """How far `part` is from the crop of `whole` that fits it best."""
    part_across, part_down = b"".join(part.across), b"".join(part.down)

    def across(x: Cut, y: Cut) -> bytes:
        return _pick(whole.across, _sources(y, _CELLS), _sources(x, _SHORT))

    def down(x: Cut, y: Cut) -> bytes:
        return _pick(whole.down, _sources(y, _SHORT), _sources(x, _CELLS))

    def best(cuts: Sequence[Cut], cropped: Callable[[Cut], bytes], target: bytes) -> Cut:
        return min(cuts, key=lambda cut: _share_different(cropped(cut), target))

    # One axis at a time: steps to the right hardly notice a small vertical shift.
    x = best(_CUTS, lambda c: across(c, (0, 0)), part_across)
    y = best(_CUTS, lambda c: down(x, c), part_down)
    x = best(_CUTS, lambda c: across(c, y), part_across)
    y = best(_near(y), lambda c: down(x, c), part_down)
    x = best(_near(x), lambda c: across(c, y), part_across)
    return _share_different(across(x, y) + down(x, y), part_across + part_down)


def _near(cut: Cut) -> list[Cut]:
    return [(cut[0] + a, cut[1] + b) for a, b in _NUDGES]


@lru_cache(maxsize=1024)
def _sources(cut: Cut, count: int) -> tuple[int, ...]:
    """For each cell of the crop, the nearest cell of the whole picture."""
    offset = 0.5 + (_CELLS - count) / 2  # the middle of what a step spans
    kept = 1 - cut[0] - cut[1]
    places = (round(cut[0] * _CELLS + (i + offset) * kept - offset) for i in range(count))
    return tuple(min(count - 1, max(0, p)) for p in places)


def _pick(rows: Sequence[bytes], ys: Sequence[int], xs: Sequence[int]) -> bytes:
    take = itemgetter(*xs)
    picked = [bytes(take(row)) for row in rows]
    return b"".join([picked[y] for y in ys])


def _share_different(a: bytes, b: bytes) -> float:
    x, y = int.from_bytes(a), int.from_bytes(b)
    marks = x.bit_count() + y.bit_count()
    return (x ^ y).bit_count() / marks if marks else 1.0
