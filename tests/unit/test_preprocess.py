from __future__ import annotations

import io

import pytest
from PIL import Image

from docai.pipeline import preprocess
from docai.pipeline.preprocess import PreprocessError


def png(w: int = 800, h: int = 400, mode: str = "RGB") -> bytes:
    img = Image.new(mode, (w, h), "white" if mode == "RGB" else (255, 0, 0, 128))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def noisy_jpeg(w: int = 1200, h: int = 900) -> bytes:
    img = Image.effect_noise((w, h), 80).convert("RGB")
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=98)
    return out.getvalue()


def size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as img:
        return img.size


def test_sniff_media_type() -> None:
    assert preprocess.sniff_media_type(png()) == "image/png"
    assert preprocess.sniff_media_type(noisy_jpeg(10, 10)) == "image/jpeg"
    assert preprocess.sniff_media_type(b"%PDF-1.7 ...") == "application/pdf"
    assert preprocess.sniff_media_type(b"hello") is None


def test_resize_fit_keeps_aspect_ratio() -> None:
    assert size(preprocess.resize(png(800, 400), 400, None)) == (400, 200)
    assert size(preprocess.resize(png(800, 400), 300, 300)) == (300, 150)
    assert size(preprocess.resize(png(100, 50), 400, 400)) == (400, 200)  # upscales to fit


def test_resize_exact_and_formats() -> None:
    out = preprocess.resize(png(800, 400, "RGBA"), 123, 456, mode="exact", fmt="jpeg")
    assert size(out) == (123, 456)
    assert preprocess.sniff_media_type(out) == "image/jpeg"
    with pytest.raises(PreprocessError):
        preprocess.resize(png(), 100, None, mode="exact")
    with pytest.raises(PreprocessError):
        preprocess.resize(png(), None, None)


def test_compress_hits_target_with_best_quality() -> None:
    src = noisy_jpeg()
    res = preprocess.compress(src, target_kb=120)
    assert res.met_target
    assert len(res.data) <= 120 * 1024
    assert len(res.data) < len(src)


def test_compress_downscales_when_quality_alone_is_not_enough() -> None:
    res = preprocess.compress(noisy_jpeg(), target_kb=8)
    assert res.met_target
    assert res.scale < 1.0


def test_normalize_applies_exif_rotation_and_caps_size() -> None:
    img = Image.new("RGB", (3000, 1000), "white")
    exif = img.getexif()
    exif[0x0112] = 6  # rotate 90 CW on display
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    out = preprocess.normalize(buf.getvalue(), max_side=1500)
    assert size(out) == (500, 1500)


def test_prepare_routes_by_type(dataset: dict[str, object]) -> None:
    sample = dataset["invoice_01"]
    doc = preprocess.prepare(sample.render(), "x.pdf")  # type: ignore[attr-defined]
    assert doc.media_type == "application/pdf"
    assert doc.text_layer and "INVOICE" in doc.text_layer
    small = preprocess.prepare(png(100, 100), "a.png")
    assert small.media_type == "image/png" and small.text_layer is None
    big = preprocess.prepare(png(5000, 1000), "b.png", max_side=2000)
    assert size(big.data) == (2000, 400)
    with pytest.raises(PreprocessError):
        preprocess.prepare(b"not a document", "c.txt")
    with pytest.raises(PreprocessError):
        preprocess.prepare(b"\x89PNG\r\n\x1a\ncorrupt", "d.png")
