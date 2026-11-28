"""AnthropicProvider tests against a mocked HTTP transport (no network, no API key).

These exercise the real SDK request serialisation and response parsing, so they catch
mistakes in request shape (structured-output schema, PDF/image blocks,
fallbacks) that a mocked client object would hide.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

from docai.llm import pricing
from docai.llm.anthropic_provider import AnthropicProvider
from docai.llm.base import LLMError, LLMRefusal, LLMTruncated, TransientLLMError, Usage
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType

PDF = PreparedDocument(b"%PDF-1.7 fake", "application/pdf", "a.pdf")
PNG = PreparedDocument(b"\x89PNG\r\n\x1a\nfake", "image/png", "a.png")


def message(
    payload: dict[str, Any] | str,
    stop_reason: str = "end_turn",
    model: str = "claude-opus-5-5",
    stop_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": text},
        ],
        "stop_reason": stop_reason,
        "stop_details": stop_details,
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
    assert body["output_config"]["effort"] == "medium"
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert set(fmt["schema"]["required"]) == {"doc_type", "confidence", "reason"}
    block = body["messages"][0]["content"][0]
    assert block["type"] == "document"
    assert block["source"]["media_type"] == "application/pdf"
    # No cache breakpoint: the two calls use different output schemas, so a cached prefix
    # would never be read and the cache-write premium would be pure overhead.
    assert "cache_control" not in block and "cache_control" not in body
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


async def test_truncated_json_maps_to_llm_truncated() -> None:
    """A max_tokens stop leaves cut-off JSON; it must not surface as a ValidationError."""
    cut = '{"data": {"merchant_name": "CAFE", "transaction_date": "2026-01-'
    p = make_provider(lambda r: httpx2.Response(200, json=message(cut, "max_tokens")))
    with pytest.raises(LLMTruncated):
        await p.extract(PNG, DocType.receipt)


async def test_refusal_with_prose_maps_to_llm_refusal() -> None:
    body = message(
        "I can't help with extracting data from this document.",
        "refusal",
        stop_details={"type": "refusal", "category": None, "explanation": "declined"},
    )
    p = make_provider(lambda r: httpx2.Response(200, json=body))
    with pytest.raises(LLMRefusal):
        await p.classify(PDF)


async def test_schema_mismatch_is_a_permanent_llm_error() -> None:
    p = make_provider(lambda r: httpx2.Response(200, json=message({"unexpected": True})))
    with pytest.raises(LLMError) as info:
        await p.classify(PDF)
    assert not isinstance(info.value, TransientLLMError)


async def test_both_calls_share_a_cacheable_prefix() -> None:
    """Same system prompt, same document block, same effort for classify and extract."""
    bodies: list[dict[str, Any]] = []
    replies = iter(
        [
            message({"doc_type": "generic_form", "confidence": 0.9, "reason": "form"}),
            message(
                {"data": {"form_title": None, "fields": []}, "uncertain_fields": [], "notes": None}
            ),
        ]
    )

    def handler(req: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(req.content))
        return httpx2.Response(200, json=next(replies))

    p = make_provider(handler)
    await p.classify(PDF)
    await p.extract(PDF, DocType.generic_form)
    a, b = bodies
    assert a["system"] == b["system"]
    assert a["messages"][0]["content"][0] == b["messages"][0]["content"][0]
    assert a["output_config"]["effort"] == b["output_config"]["effort"] == "medium"


async def test_unknown_model_is_charged_worst_case_and_flagged() -> None:
    payload = {"doc_type": "invoice", "confidence": 0.9, "reason": "x"}
    body = message(payload, model="claude-some-fallback")
    p = make_provider(lambda r: httpx2.Response(200, json=body))
    out = await p.classify(PDF)
    assert out.usage.model == "claude-some-fallback"
    assert out.usage.cost_is_upper_bound
    assert out.usage.cost_usd == pricing.cost(pricing.WORST_CASE, 1200, 300, 1000, 0)
    priced = Usage(provider="anthropic", model="claude-opus-5-5", cost_usd=0.01)
    total = priced + out.usage
    assert total.cost_is_upper_bound and total.cost_usd > 0.01


async def test_fallback_iterations_are_costed_per_model() -> None:
    payload = {"doc_type": "invoice", "confidence": 0.9, "reason": "x"}
    body = message(payload, model="claude-opus-4-8")
    body["usage"]["iterations"] = [
        {
            "type": "message",
            "model": "claude-opus-5-5",
            "input_tokens": 1000,
            "output_tokens": 50,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        {
            "type": "fallback_message",
            "model": "claude-opus-4-8",
            "input_tokens": 1000,
            "output_tokens": 200,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    ]
    out = await make_provider(lambda r: httpx2.Response(200, json=body)).classify(PDF)
    expected = pricing.cost(pricing.ANTHROPIC["claude-opus-5-5"], 1000, 50) + pricing.cost(
        pricing.ANTHROPIC["claude-opus-4-8"], 1000, 200
    )
    assert out.usage.cost_usd == pytest.approx(expected)
    assert out.usage.input_tokens == 2000 and not out.usage.cost_is_upper_bound


def test_haiku_pricing_and_no_server_fallback() -> None:
    small, known = pricing.anthropic_price("claude-haiku-5-5", 50_000)
    large, _ = pricing.anthropic_price("claude-haiku-5-5", 150_000)
    assert known and (small.input, small.output) == (0.10, 0.50)
    assert (large.input, large.output) == (0.50, 2.50)
    assert not AnthropicProvider(model="claude-haiku-5-5", client=object()).server_fallbacks  # type: ignore[arg-type]
    assert AnthropicProvider(client=object()).server_fallbacks  # type: ignore[arg-type]


async def test_sdk_does_not_retry_and_timeouts_are_not_retried() -> None:
    assert AnthropicProvider().client.max_retries == 0
    calls = 0

    def overloaded(req: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(529, json={"type": "error", "error": {"type": "x", "message": "m"}})

    with pytest.raises(TransientLLMError):
        await make_provider(overloaded).classify(PDF)
    assert calls == 1

    def slow(req: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=req)

    with pytest.raises(LLMError) as info:
        await make_provider(slow).classify(PDF)
    assert not isinstance(info.value, TransientLLMError)


async def test_api_error_text_is_not_exposed() -> None:
    secret = "internal detail sk-ant-SECRET in error"
    err = {"type": "error", "error": {"type": "invalid_request_error", "message": secret}}
    p = make_provider(lambda r: httpx2.Response(400, json=err, headers={"request-id": "req_9"}))
    with pytest.raises(LLMError) as info:
        await p.classify(PDF)
    assert "SECRET" not in str(info.value)
    assert "400" in str(info.value) and "req_9" in str(info.value)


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
