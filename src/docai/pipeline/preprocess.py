"""Image/PDF preprocessing. Ported and extended from the legacy Pillow tools.

Used in two places: the stateless ``/v1/preprocess/*`` endpoints, and the extraction
pipeline (normalize before sending pixels to a vision model).
"""

from __future__ import annotations

import io
import time
from dataclasses import dataclass
from typing import Literal

import anyio
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

ImageFormat = Literal["jpeg", "png", "webp"]
MIME = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
# Formats Claude's vision input accepts directly; anything else is converted to PNG.
VISION_NATIVE = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_PIXELS = 40_000_000  # decompression-bomb guard, checked from the header before decoding
MAX_PDF_PAGES = 50  # the Claude API accepts far more; this bounds cost and latency per job
MAX_OUTPUT_PIXELS = 25_000_000  # resize output cap: a 1x1 PNG must not become 100 MP

_limiters: dict[int, anyio.CapacityLimiter] = {}


def cpu_limiter(slots: int) -> anyio.CapacityLimiter:
    """Process-wide cap on concurrent image/PDF decodes (each can hold ~40 MP in memory)."""
    if slots not in _limiters:
        _limiters[slots] = anyio.CapacityLimiter(slots)
    return _limiters[slots]


def check_deadline(deadline: float | None, stage: str) -> None:
    """Cooperative timeout. Python threads cannot be interrupted, so long steps check the
    deadline between stages (and per PDF page); a single Pillow call is bounded by the pixel
    caps instead."""
    if deadline is not None and time.monotonic() > deadline:
        raise PreprocessError(f"preprocessing exceeded its time budget (during {stage})")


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


def _check_header(img: Image.Image, max_pixels: int) -> None:
    """Reject before decoding. (Pillow itself only *raises* above 2x MAX_IMAGE_PIXELS.)"""
    w, h = img.size
    if w * h > max_pixels:
        raise PreprocessError(f"image is {w}x{h}; the limit is {max_pixels:,} pixels")
    if getattr(img, "n_frames", 1) > 1:
        raise PreprocessError(
            "multi-page / animated images are not supported; upload a PDF or a single frame"
        )


def open_image(data: bytes, max_pixels: int = MAX_PIXELS) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))  # lazy: reads only the header
        _check_header(img, max_pixels)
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
    max_pixels: int = MAX_PIXELS,
    max_output_pixels: int = MAX_OUTPUT_PIXELS,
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
    img = open_image(data, max_pixels)
    if mode == "exact":
        if not (width and height):
            raise PreprocessError("mode=exact needs both width and height")
        _check_output(width, height, max_output_pixels)
        out = img.resize((width, height), Image.Resampling.LANCZOS)
    else:
        w = width or round(img.width * (height or 0) / img.height)
        h = height or round(img.height * w / img.width)
        ratio = min(w / img.width, h / img.height)  # scale to fit the box, up or down
        size = (max(1, round(img.width * ratio)), max(1, round(img.height * ratio)))
        _check_output(*size, max_output_pixels)
        out = img.resize(size, Image.Resampling.LANCZOS)
    return encode(out, fmt, quality=95)


MAX_COMPRESS_ROUNDS = 4


@dataclass
class CompressResult:
    data: bytes
    quality: int
    scale: float
    met_target: bool


def _check_output(w: int, h: int, max_output_pixels: int) -> None:
    if w * h > max_output_pixels:
        raise PreprocessError(f"output {w}x{h} exceeds {max_output_pixels:,} pixels")


def compress(
    data: bytes,
    target_kb: int,
    fmt: Literal["jpeg", "webp"] = "jpeg",
    max_pixels: int = MAX_PIXELS,
) -> CompressResult:
    """Smallest-loss encoding under ``target_kb``.

    Binary-searches encoder quality (legacy code stepped through 5 fixed values). If even
    quality 20 is too large, it estimates the downscale needed from the size ratio and tries
    again. Work is bounded: at most ``MAX_COMPRESS_ROUNDS`` rounds of ~7 encodes each.
    """
    if target_kb < 5:
        raise PreprocessError("target_kb must be >= 5")
    budget = target_kb * 1024
    img = open_image(data, max_pixels)
    img = _flatten(img) if fmt == "jpeg" else img
    scale = 1.0
    for _ in range(MAX_COMPRESS_ROUNDS):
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
        smallest = len(encode(work, fmt, quality=20))
        # Encoded size scales roughly with pixel count, i.e. with scale squared.
        scale *= max(0.1, min(0.9, 0.9 * (budget / smallest) ** 0.5))
        if scale < 0.01:
            break
    out = encode(work, fmt, quality=20)
    return CompressResult(out, 20, round(scale, 3), len(out) <= budget)


def normalize(
    data: bytes, max_side: int = 2000, grayscale: bool = False, max_pixels: int = MAX_PIXELS
) -> bytes:
    """EXIF-rotate, flatten, optionally grayscale, and cap the long side. Output PNG."""
    img = open_image(data, max_pixels)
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


def pdf_page_count(data: bytes) -> int:
    try:
        return len(PdfReader(io.BytesIO(data)).pages)
    except (PdfReadError, ValueError, KeyError, OSError) as exc:
        raise PreprocessError(f"unreadable PDF: {exc}") from exc


def pdf_info(
    data: bytes, max_pages: int = MAX_PDF_PAGES, deadline: float | None = None
) -> tuple[int, str]:
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = len(reader.pages)
        if pages > max_pages:
            raise PreprocessError(f"PDF has {pages} pages; the limit is {max_pages}")
        chunks = []
        for i, page in enumerate(reader.pages):
            check_deadline(deadline, f"PDF text extraction, page {i + 1}")
            chunks.append(page.extract_text() or "")
        text = "\n".join(chunks)
    except (PdfReadError, ValueError, KeyError, OSError) as exc:
        if isinstance(exc, PreprocessError):
            raise
        raise PreprocessError(f"unreadable PDF: {exc}") from exc
    return pages, text


def inspect_upload(
    data: bytes, max_pdf_pages: int = MAX_PDF_PAGES, max_pixels: int = MAX_PIXELS
) -> tuple[str, int]:
    """Cheap checks at upload time (header-only for images). Returns (media_type, pages)."""
    media = sniff_media_type(data)
    if media is None:
        raise PreprocessError("unsupported file type")
    if media == "application/pdf":
        pages = pdf_page_count(data)
        if pages > max_pdf_pages:
            raise PreprocessError(f"PDF has {pages} pages; the limit is {max_pdf_pages}")
        if pages == 0:
            raise PreprocessError("PDF has no pages")
        return media, pages
    try:
        with Image.open(io.BytesIO(data)) as img:
            _check_header(img, max_pixels)
    except (UnidentifiedImageError, OSError) as exc:
        raise PreprocessError(f"not a readable image: {exc}") from exc
    return media, 1


def prepare(
    data: bytes,
    filename: str,
    max_side: int = 2000,
    max_pdf_pages: int = MAX_PDF_PAGES,
    max_pixels: int = MAX_PIXELS,
    deadline: float | None = None,
) -> PreparedDocument:
    media = sniff_media_type(data)
    if media is None:
        raise PreprocessError(
            "unsupported file type (expected PDF, PNG, JPEG, WEBP, GIF, TIFF, BMP)"
        )
    if media == "application/pdf":
        pages, text = pdf_info(data, max_pdf_pages, deadline)
        return PreparedDocument(data, media, filename, pages, text.strip() or None)
    img = open_image(data, max_pixels)  # validates the image and applies EXIF rotation
    check_deadline(deadline, "image decode")
    needs_resize = max(img.size) > max_side
    with Image.open(io.BytesIO(data)) as raw:
        rotated = raw.getexif().get(0x0112, 1) != 1
    if media in VISION_NATIVE and not needs_resize and not rotated:
        return PreparedDocument(data, media, filename)
    return PreparedDocument(normalize(data, max_side, max_pixels=max_pixels), "image/png", filename)
