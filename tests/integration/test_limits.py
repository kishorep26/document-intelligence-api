"""Upload limits are enforced while streaming, before the body is buffered or auth runs."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fpdf import FPDF
from PIL import Image

from docai.core.config import Settings
from docai.core.limits import BodySizeLimitMiddleware
from docai.db.models import ApiKey
from tests.integration.conftest import submit


async def test_declared_content_length_rejected_without_reading_body() -> None:
    calls = {"app": 0, "receive": 0}

    async def app(scope: Any, receive: Any, send: Any) -> None:
        calls["app"] += 1

    async def receive() -> dict[str, Any]:
        calls["receive"] += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    mw = BodySizeLimitMiddleware(app, max_bytes=1000)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/documents",
        "headers": [(b"content-length", b"5000000000")],
    }
    await mw(scope, receive, send)
    assert sent[0]["status"] == 413
    assert calls == {"app": 0, "receive": 0}


async def test_streamed_body_over_limit_is_cut_off(
    app_client: httpx.AsyncClient, settings: Settings, api_key: ApiKey
) -> None:
    limit = settings.max_upload_mb * 2**20

    async def chunks() -> AsyncIterator[bytes]:  # no Content-Length: chunked upload
        yield (
            b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n'
            b"Content-Type: application/pdf\r\n\r\n%PDF-1.4\n"
        )
        for _ in range(limit // 2**16 + 64):
            yield b"0" * 2**16

    r = await app_client.post(
        "/v1/documents",
        content=chunks(),
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert r.status_code == 413, r.text


async def test_oversized_upload_rejected_before_auth(app_client: httpx.AsyncClient) -> None:
    r = await app_client.post(
        "/v1/documents",
        content=b"0" * 10,
        headers={"Authorization": "Bearer wrong", "Content-Length": str(10**10)},
    )
    assert r.status_code == 413


async def test_upload_time_document_checks(app_client: httpx.AsyncClient, api_key: ApiKey) -> None:
    pdf = FPDF()
    for _ in range(51):
        pdf.add_page()
    r = await submit(app_client, bytes(pdf.output()), "long.pdf")
    assert r.status_code == 422 and "limit is 50" in r.text

    frames = [Image.new("RGB", (20, 20), c) for c in ("red", "blue")]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:])
    r = await submit(app_client, buf.getvalue(), "anim.gif")
    assert r.status_code == 422 and "multi-page" in r.text
