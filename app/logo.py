"""Check and clean an uploaded logo without ever unpacking a huge picture."""

from __future__ import annotations

import io

from PIL import Image, UnidentifiedImageError

MAX_LOGO_BYTES = 2 * 1024 * 1024
#: Checked from the file header, before any pixel is decoded: a 17 KB file can unpack to hundreds of MB.
MAX_LOGO_PIXELS = 8_000_000
#: A logo stored before that check existed is still drawn up to this size.
MAX_STORED_LOGO_PIXELS = 25_000_000
MAX_LOGO_SIDE = 1024
ALLOWED_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}


def clean_logo(raw_bytes: bytes) -> tuple[bytes, str]:
    """``(image bytes, extension)``, at most 1024 px wide or high and without metadata."""
    if not raw_bytes:
        raise ValueError("Uploaded logo file is empty.")
    if len(raw_bytes) > MAX_LOGO_BYTES:
        raise ValueError("Organization logo must be 2 MB or smaller.")
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=list(ALLOWED_FORMATS)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            if width * height > MAX_LOGO_PIXELS:
                raise ValueError(f"This logo is {width} × {height} pixels. Use one of at most 2800 × 2800.")
            img.load()
            clean = img
            if fmt == "JPEG" and img.mode not in ("RGB", "L"):
                clean = img.convert("RGB")
            elif img.mode == "P":
                clean = img.convert("RGBA")
            if max(clean.size) > MAX_LOGO_SIDE:
                clean.thumbnail((MAX_LOGO_SIDE, MAX_LOGO_SIDE), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            clean.save(out, format=fmt)
            return out.getvalue(), ALLOWED_FORMATS[fmt]
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ValueError("Logo must be a valid PNG, JPEG or WebP image.") from exc
