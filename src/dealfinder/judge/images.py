"""Photos made ready for Claude: upright, small enough, without metadata, of known token cost."""

import base64
import math
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps

from contracts.models import Photo

# Tuning. A photo costs ceil(width/28) * ceil(height/28) tokens, for both our models up to 4,784.
MAX_EDGE = 1568
MAX_TOKENS = 1568  # 1092 x 1092 px is 1,521
JPEG_QUALITY = 90
MAX_SOURCE_PIXELS = 50_000_000  # refuse decompression bombs
PATCH = 28


@dataclass(frozen=True)
class PreparedPhoto:
    data: str  # base64 JPEG
    tokens: int


def _tokens(width: int, height: int) -> int:
    return math.ceil(width / PATCH) * math.ceil(height / PATCH)


def _fit(width: int, height: int) -> tuple[int, int]:
    scale = min(1.0, MAX_EDGE / max(width, height))
    while True:
        size = max(1, int(width * scale)), max(1, int(height * scale))
        if _tokens(*size) <= MAX_TOKENS:
            return size
        scale *= 0.99


def prepare(photo: Photo) -> PreparedPhoto | None:
    """None if the bytes are not a readable image. Slow: call it in a thread."""
    try:
        with Image.open(BytesIO(photo.content), formats=("JPEG", "PNG", "WEBP", "GIF")) as opened:
            if opened.width * opened.height > MAX_SOURCE_PIXELS:
                return None
            image = ImageOps.exif_transpose(opened).convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    size = _fit(*image.size)
    if size != image.size:
        image = image.resize(size, Image.Resampling.LANCZOS)
    out = BytesIO()
    image.save(out, "JPEG", quality=JPEG_QUALITY)
    return PreparedPhoto(base64.b64encode(out.getvalue()).decode("ascii"), _tokens(*size))
