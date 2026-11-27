"""Image/PDF preprocessing. Ported and extended from the legacy Pillow tools.

Used in two places: the stateless ``/v1/preprocess/*`` endpoints, and the extraction
pipeline (normalize before sending pixels to a vision model).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Literal

from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

ImageFormat = Literal["jpeg", "png", "webp"]
MIME = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
# Formats Claude's vision input accepts directly; anything else is converted to PNG.
VISION_NATIVE = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_PIXELS = 50_000_000  # decompression-bomb guard


class PreprocessError(ValueError):
    pass


def sniff_media_type(data: bytes) -> str | None:
    """Identify a file from its magic bytes; never trust the client's Content-Type."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def open_image(data: bytes) -> Image.Image:
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise PreprocessError(f"not a readable image: {exc}") from exc
    return ImageOps.exif_transpose(img)  # honour camera orientation


def _flatten(img: Image.Image) -> Image.Image:
    """RGBA/LA/P -> RGB on a white background (JPEG has no alpha channel)."""
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img.convert("RGB") if img.mode != "RGB" else img


def encode(img: Image.Image, fmt: ImageFormat, quality: int = 90) -> bytes:
    out = io.BytesIO()
    if fmt == "jpeg":
        _flatten(img).save(out, format="JPEG", quality=quality, optimize=True)
    elif fmt == "webp":
        img.save(out, format="WEBP", quality=quality)
    else:
        img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def resize(
    data: bytes,
    width: int | None,
    height: int | None,
    mode: Literal["fit", "exact"] = "fit",
    fmt: ImageFormat = "jpeg",
) -> bytes:
    """Resize an image.

    ``fit`` keeps the aspect ratio inside the box (legacy "MAR"); ``exact`` stretches to the
    exact size (legacy "hard").
    """
    if not width and not height:
        raise PreprocessError("width or height is required")
    for v in (width, height):
        if v is not None and not 1 <= v <= 10_000:
            raise PreprocessError("dimensions must be between 1 and 10000 px")
    img = open_image(data)
    if mode == "exact":
        if not (width and height):
            raise PreprocessError("mode=exact needs both width and height")
        out = img.resize((width, height), Image.Resampling.LANCZOS)
    else:
        w = width or round(img.width * (height or 0) / img.height)
        h = height or round(img.height * w / img.width)
        ratio = min(w / img.width, h / img.height)  # scale to fit the box, up or down
        size = (max(1, round(img.width * ratio)), max(1, round(img.height * ratio)))
        out = img.resize(size, Image.Resampling.LANCZOS)
    return encode(out, fmt, quality=95)


@dataclass
class CompressResult:
    data: bytes
    quality: int
    scale: float
    met_target: bool


def compress(data: bytes, target_kb: int, fmt: Literal["jpeg", "webp"] = "jpeg") -> CompressResult:
    """Smallest-loss encoding under ``target_kb``.

    Binary-searches encoder quality (legacy code stepped through 5 fixed values), then
    downsizes in 15% steps if even quality 20 is too large.
    """
    if target_kb < 5:
        raise PreprocessError("target_kb must be >= 5")
    budget = target_kb * 1024
    img = _flatten(open_image(data)) if fmt == "jpeg" else open_image(data)
    scale = 1.0
    while True:
        work = img
        if scale < 1.0:
            size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
            work = img.resize(size, Image.Resampling.LANCZOS)
        lo, hi, best = 20, 95, None
        while lo <= hi:
            q = (lo + hi) // 2
            out = encode(work, fmt, quality=q)
            if len(out) <= budget:
                best, lo = (out, q), q + 1
            else:
                hi = q - 1
        if best:
            return CompressResult(best[0], best[1], round(scale, 3), True)
        if scale < 0.1:
            out = encode(work, fmt, quality=20)
            return CompressResult(out, 20, round(scale, 3), False)
        scale *= 0.85


def normalize(data: bytes, max_side: int = 2000, grayscale: bool = False) -> bytes:
    """EXIF-rotate, flatten, optionally grayscale, and cap the long side. Output PNG."""
    img = open_image(data)
    img = _flatten(img)
    if grayscale:
        img = ImageOps.grayscale(img)
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    return encode(img, "png")


@dataclass
class PreparedDocument:
    """What the LLM layer receives: model-ready bytes plus any text layer we could read."""

    data: bytes
    media_type: str
    filename: str
    page_count: int = 1
    text_layer: str | None = None


def pdf_info(data: bytes) -> tuple[int, str]:
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = len(reader.pages)
        text = "\n".join((p.extract_text() or "") for p in reader.pages[:50])
    except (PdfReadError, ValueError, KeyError) as exc:
        raise PreprocessError(f"unreadable PDF: {exc}") from exc
    return pages, text


def prepare(data: bytes, filename: str, max_side: int = 2000) -> PreparedDocument:
    media = sniff_media_type(data)
    if media is None:
        raise PreprocessError(
            "unsupported file type (expected PDF, PNG, JPEG, WEBP, GIF, TIFF, BMP)"
        )
    if media == "application/pdf":
        pages, text = pdf_info(data)
        return PreparedDocument(data, media, filename, pages, text.strip() or None)
    img = open_image(data)  # validates the image and applies EXIF rotation
    needs_resize = max(img.size) > max_side
    with Image.open(io.BytesIO(data)) as raw:
        rotated = raw.getexif().get(0x0112, 1) != 1
    if media in VISION_NATIVE and not needs_resize and not rotated:
        return PreparedDocument(data, media, filename)
    return PreparedDocument(normalize(data, max_side), "image/png", filename)
