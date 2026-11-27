"""AnthropicProvider tests against a mocked HTTP transport (no network, no API key).

These exercise the real SDK request serialisation and response parsing, so they catch
mistakes in request shape (structured-output schema, PDF/image blocks, cache_control,
fallbacks) that a mocked client object would hide.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from docai.llm.anthropic_provider import AnthropicProvider, estimate_cost
from docai.llm.base import LLMError, LLMRefusal, TransientLLMError
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType

PDF = PreparedDocument(b"%PDF-1.7 fake", "application/pdf", "a.pdf")
PNG = PreparedDocument(b"\x89PNG\r\n\x1a\nfake", "image/png", "a.png")


def message(payload: dict[str, Any], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": json.dumps(payload)},
        ],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 0,
        },
    }


def make_provider(
    handler: Callable[[httpx2.Request], httpx2.Response], **kw: Any
) -> AnthropicProvider:
    client = AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicProvider(client=client, **kw)


async def test_classify_request_shape_and_parsing() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(req.content)
        seen["headers"] = dict(req.headers)
        payload = {"doc_type": "invoice", "confidence": 0.97, "reason": "has invoice number"}
        return httpx2.Response(200, json=message(payload), headers={"request-id": "req_1"})

    result = await make_provider(handler).classify(PDF)
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen["headers"]["anthropic-beta"]
    assert body["output_config"]["effort"] == "low"
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert set(fmt["schema"]["required"]) == {"doc_type", "confidence", "reason"}
    block = body["messages"][0]["content"][0]
    assert block["type"] == "document"
    assert block["source"]["media_type"] == "application/pdf"
    assert block["cache_control"] == {"type": "ephemeral"}
    assert "thinking" not in body and "temperature" not in body

    assert result.output.doc_type == DocType.invoice
    assert result.usage.cache_read_input_tokens == 1000
    assert result.usage.request_ids == ["req_1"]
    assert result.usage.cost_usd == pytest.approx((1200 * 4 + 300 * 20 + 1000 * 0.2) / 1e6)


async def test_extract_uses_doc_type_schema_and_image_block() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen["body"] = json.loads(req.content)
        payload = {
            "data": {
                "merchant_name": "CAFE",
                "transaction_date": "2026-01-02",
                "transaction_time": None,
                "currency": "USD",
                "line_items": [],
                "subtotal": None,
                "tax": None,
                "tip": None,
                "total": 4.5,
                "payment_method": None,
            },
            "uncertain_fields": ["transaction_time"],
            "notes": None,
        }
        return httpx2.Response(200, json=message(payload))

    out = await make_provider(handler, server_fallbacks=False).extract(PNG, DocType.receipt)
    body = seen["body"]
    assert "fallbacks" not in body
    assert body["output_config"]["effort"] == "medium"
    assert body["messages"][0]["content"][0]["type"] == "image"
    data_schema = body["output_config"]["format"]["schema"]
    assert "data" in data_schema["properties"]
    assert out.output.data["total"] == 4.5
    assert out.output.uncertain_fields == ["transaction_time"]


async def test_refusal_and_truncation_are_permanent_errors() -> None:
    payload = {"doc_type": "invoice", "confidence": 1, "reason": "x"}
    p = make_provider(lambda r: httpx2.Response(200, json=message(payload, "refusal")))
    with pytest.raises(LLMRefusal):
        await p.classify(PDF)
    p = make_provider(lambda r: httpx2.Response(200, json=message(payload, "max_tokens")))
    with pytest.raises(LLMError):
        await p.classify(PDF)


@pytest.mark.parametrize(
    ("status", "exc"), [(429, TransientLLMError), (529, TransientLLMError), (400, LLMError)]
)
async def test_http_errors_are_classified(status: int, exc: type[Exception]) -> None:
    err = {"type": "error", "error": {"type": "x", "message": "boom"}}
    p = make_provider(lambda r: httpx2.Response(status, json=err))
    with pytest.raises(exc) as info:
        await p.classify(PDF)
    if exc is LLMError:
        assert not isinstance(info.value, TransientLLMError)


def test_unknown_model_has_no_cost() -> None:
    assert estimate_cost("some-other-model", object()) is None
