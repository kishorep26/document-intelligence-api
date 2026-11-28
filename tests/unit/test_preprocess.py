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


def test_pixel_limit_is_enforced_from_the_header_before_decoding() -> None:
    # 9000 x 9000 = 81 MP: above our 40 MP limit but below Pillow's own 2x error threshold.
    big = png(9000, 9000)
    with pytest.raises(PreprocessError, match="limit"):
        preprocess.open_image(big)
    with pytest.raises(PreprocessError, match="limit"):
        preprocess.inspect_upload(big)


def test_multi_frame_images_are_rejected() -> None:
    frames = [Image.new("RGB", (50, 50), c) for c in ("red", "blue")]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:])
    with pytest.raises(PreprocessError, match="multi-page"):
        preprocess.prepare(buf.getvalue(), "a.gif")
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    with pytest.raises(PreprocessError, match="multi-page"):
        preprocess.inspect_upload(buf.getvalue())


def test_pdf_page_cap() -> None:
    from fpdf import FPDF

    pdf = FPDF()
    for _ in range(4):
        pdf.add_page()
    data = bytes(pdf.output())
    assert preprocess.inspect_upload(data, max_pdf_pages=4) == ("application/pdf", 4)
    with pytest.raises(PreprocessError, match="limit is 3"):
        preprocess.inspect_upload(data, max_pdf_pages=3)
    with pytest.raises(PreprocessError, match="limit is 3"):
        preprocess.prepare(data, "a.pdf", max_pdf_pages=3)


def test_compress_work_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    real = preprocess.encode

    def counting(*a: object, **kw: object) -> bytes:
        nonlocal calls
        calls += 1
        return real(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(preprocess, "encode", counting)
    res = preprocess.compress(noisy_jpeg(1600, 1200), target_kb=5)
    assert calls <= preprocess.MAX_COMPRESS_ROUNDS * 9 + 1
    assert res.scale < 1.0


async def test_pipeline_prepare_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, dataset: dict[str, object]
) -> None:
    import threading

    from docai.llm.fake import FakeProvider
    from docai.pipeline import service

    seen: list[bool] = []
    real = service.prepare

    def spy(*a: object, **kw: object) -> preprocess.PreparedDocument:
        seen.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(service, "prepare", spy)
    sample = dataset["invoice_01"]
    await service.run_pipeline(FakeProvider(), sample.render(), "a.pdf")  # type: ignore[attr-defined]
    assert seen == [False]


def test_cooperative_deadline() -> None:
    import time

    with pytest.raises(PreprocessError, match="time budget"):
        preprocess.prepare(png(100, 100), "a.png", deadline=time.monotonic() - 1)


def test_pdf_text_extraction_checks_deadline_per_page(dataset: dict[str, object]) -> None:
    import time

    sample = dataset["invoice_01"]
    with pytest.raises(PreprocessError, match="page 1"):
        preprocess.prepare(sample.render(), "a.pdf", deadline=time.monotonic() - 1)  # type: ignore[attr-defined]


def test_resize_output_is_capped() -> None:
    tiny = png(1, 1)
    with pytest.raises(PreprocessError, match="exceeds"):
        preprocess.resize(tiny, 10_000, 10_000)
    with pytest.raises(PreprocessError, match="exceeds"):
        preprocess.resize(tiny, 10_000, 10_000, mode="exact")
    assert size(preprocess.resize(tiny, 100, 100)) == (100, 100)


def test_pixel_limit_is_configurable_and_decodes_are_rate_limited() -> None:
    with pytest.raises(PreprocessError, match="limit"):
        preprocess.open_image(png(200, 200), max_pixels=10_000)
    limiter = preprocess.cpu_limiter(2)
    assert limiter.total_tokens == 2
    assert preprocess.cpu_limiter(2) is limiter  # shared per process
