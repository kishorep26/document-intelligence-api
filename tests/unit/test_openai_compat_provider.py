"""OpenAI-compatible (Groq) provider against a mocked HTTP transport."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from PIL import Image

from docai.llm import pricing
from docai.llm.base import LLMError, LLMRefusal, LLMTruncated, TransientLLMError
from docai.llm.openai_compat import OpenAICompatProvider, strict_schema
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import EXTRACTION_ENVELOPES, Classification, DocType


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (3000, 1000), (255, 255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


IMG = PreparedDocument(_png(), "image/png", "a.png")
PDF_TEXT = PreparedDocument(b"%PDF", "application/pdf", "a.pdf", text_layer="INVOICE #1")
PDF_SCAN = PreparedDocument(b"%PDF", "application/pdf", "b.pdf", text_layer=None)


def completion(content: str, finish: str = "stop") -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "model": "qwen/qwen3.8-27b",
        "choices": [
            {"message": {"role": "assistant", "content": content}, "finish_reason": finish}
        ],
        "usage": {"prompt_tokens": 2500, "completion_tokens": 120},
    }


def make(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> OpenAICompatProvider:
    client = httpx.AsyncClient(
        base_url="https://groq.test/v1", transport=httpx.MockTransport(handler)
    )
    return OpenAICompatProvider(api_key="k", client=client, **kw)


CLASSIFIED = json.dumps({"doc_type": "invoice", "confidence": 0.8, "reason": "r"})


async def test_image_request_shape_and_unpriced_cost() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=completion(CLASSIFIED))

    out = await make(handler).classify(IMG)
    body = seen["body"]
    assert seen["url"].endswith("/chat/completions")
    assert body["model"] == "qwen/qwen3.8-27b"
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    image = body["messages"][1]["content"][0]
    assert image["type"] == "image_url"
    assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert out.output.doc_type == DocType.invoice
    assert out.usage.cost_is_upper_bound
    assert out.usage.cost_usd == pricing.cost(pricing.WORST_CASE, 2500, 120)


async def test_configured_price_and_pdf_text_layer() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=completion(CLASSIFIED))

    out = await make(handler, price_in=0.0, price_out=0.0).classify(PDF_TEXT)
    text = seen["body"]["messages"][1]["content"][0]["text"]
    assert "INVOICE #1" in text
    assert out.usage.cost_usd == 0.0 and not out.usage.cost_is_upper_bound


async def test_scanned_pdf_is_rejected_without_a_call() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("must not call the API")

    with pytest.raises(LLMError, match="scanned"):
        await make(handler).classify(PDF_SCAN)


@pytest.mark.parametrize(
    ("response", "exc"),
    [
        (httpx.Response(200, json=completion('{"doc_type": "inv', "length")), LLMTruncated),
        (httpx.Response(200, json=completion("", "content_filter")), LLMRefusal),
        (httpx.Response(200, json=completion('{"nope": 1}')), LLMError),
        (httpx.Response(429, json={"error": {"message": "slow down"}}), TransientLLMError),
        (httpx.Response(400, json={"error": {"message": "secret detail"}}), LLMError),
    ],
)
async def test_error_mapping(response: httpx.Response, exc: type[Exception]) -> None:
    with pytest.raises(exc) as info:
        await make(lambda r: response).classify(IMG)
    assert "secret" not in str(info.value)
    if exc is LLMError:
        assert not isinstance(info.value, TransientLLMError)


def test_strict_schema_requires_every_property() -> None:
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" and "properties" in node:
                assert set(node["required"]) == set(node["properties"])
                assert node["additionalProperties"] is False
            assert "default" not in node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    for model in (Classification, *EXTRACTION_ENVELOPES.values()):
        walk(strict_schema(model))
