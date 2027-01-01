"""Cover images: measure them and make thumbnails with Pillow (MIT-CMU licence). Covers come from
untrusted files, so only common raster formats are opened, with a pixel limit against
decompression bombs; anything Pillow can't read simply gets no thumbnail."""

import io
from dataclasses import dataclass

from PIL import Image

THUMBNAIL_PX = 400  # longest side
MAX_PIXELS = 60_000_000
FORMATS = ["JPEG", "PNG", "GIF", "WEBP"]
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


@dataclass(frozen=True)
class Picture:
    data: bytes
    media_type: str
    width: int | None
    height: int | None


def size_of(data: bytes) -> tuple[int, int] | None:
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as image:
            return image.size
    except Exception:  # not an image Pillow reads safely: no dimensions
        return None


def thumbnail(data: bytes) -> Picture | None:
    """A JPEG no larger than THUMBNAIL_PX on its longest side, or None."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as image:
            image.draft("RGB", (THUMBNAIL_PX * 2, THUMBNAIL_PX * 2))  # JPEG: decode smaller
            image.thumbnail((THUMBNAIL_PX, THUMBNAIL_PX))
            rgb = image.convert("RGB")
            out = io.BytesIO()
            rgb.save(out, "JPEG", quality=85, optimize=True)
            return Picture(out.getvalue(), "image/jpeg", rgb.width, rgb.height)
    except Exception:  # damaged, a bomb, or an unsupported format
        return None
