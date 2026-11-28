"""Provider rate limits: header parsing, typed errors, and eval-runner retries."""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
import httpx2
import pytest
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient
from evals import run_eval
from PIL import Image

from docai.llm.anthropic_provider import AnthropicProvider
from docai.llm.base import ClassifyResult, ExtractResult, RateLimitedError
from docai.llm.fake import FakeProvider
from docai.llm.openai_compat import OpenAICompatProvider
from docai.llm.ratelimit import DEFAULT_WAIT_S, parse_duration, retry_after_seconds
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [
        ("2m59.56s", 179.56),
        ("7.66s", 7.66),
        ("120ms", 0.12),
        ("1h2m3s", 3723.0),
        ("3", 3.0),
        ("0.5", 0.5),
        ("soon", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_duration(raw: str | None, seconds: float | None) -> None:
    assert parse_duration(raw) == (pytest.approx(seconds) if seconds is not None else None)


def test_retry_after_prefers_explicit_header() -> None:
    assert retry_after_seconds({"retry-after": "2", "x-ratelimit-reset-tokens": "40s"}) == 2.0


def test_retry_after_uses_token_reset_not_daily_request_reset() -> None:
    headers = {
        "x-ratelimit-reset-tokens": "7.66s",
        "x-ratelimit-reset-requests": "2m59.56s",
        "x-ratelimit-remaining-requests": "990",
    }
    assert retry_after_seconds(headers) == pytest.approx(7.66)
    exhausted = {**headers, "x-ratelimit-remaining-requests": "0"}
    assert retry_after_seconds(exhausted) == pytest.approx(179.56)


def test_retry_after_default_and_bounds() -> None:
    assert retry_after_seconds({}) == DEFAULT_WAIT_S
    assert retry_after_seconds({"retry-after": "0"}) == 0.5
    assert retry_after_seconds({"retry-after": "999999"}) == 3600.0


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), "white").save(buf, format="PNG")
    return buf.getvalue()


IMG = PreparedDocument(_png(), "image/png", "a.png")


async def test_groq_429_is_rate_limited_with_wait() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "Rate limit reached for model ... tokens per minute"}},
            headers={"retry-after": "12", "x-ratelimit-reset-tokens": "11.5s"},
        )

    client = httpx.AsyncClient(base_url="https://g.test/v1", transport=httpx.MockTransport(handler))
    p = OpenAICompatProvider(api_key="k", client=client)
    with pytest.raises(RateLimitedError) as info:
        await p.classify(IMG)
    assert info.value.retry_after_s == 12.0
    assert "Rate limit reached" not in str(info.value)


async def test_anthropic_429_is_rate_limited_with_wait() -> None:
    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            429,
            json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}},
            headers={"retry-after": "30"},
        )

    client = AsyncAnthropic(
        api_key="k",
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(RateLimitedError) as info:
        await AnthropicProvider(client=client).classify(IMG)
    assert info.value.retry_after_s == 30.0


class ThrottledFake(FakeProvider):
    """Raises a 429 for the first ``failures`` classify calls, then behaves normally."""

    def __init__(self, failures: int, wait: float = 5.0) -> None:
        self.failures, self.wait, self.calls = failures, wait, 0

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise RateLimitedError("rate limited", self.wait)
        return await super().classify(doc)

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        return await super().extract(doc, doc_type)


async def test_eval_retries_rate_limits_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = ThrottledFake(failures=3)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(run_eval, "build_provider", lambda settings: provider)
    monkeypatch.setattr(run_eval, "_sleep", fake_sleep)
    result = await run_eval.evaluate("fake", concurrency=1, limit=2)
    s = result["summary"]
    assert s["errors"] == 0
    assert s["rate_limit_retries"] == 3
    assert len(slept) == 3 and all(5.0 <= w <= 6.5 for w in slept)  # retry-after + jitter
    assert s["rate_limit_wait_s"] == pytest.approx(sum(slept), abs=0.1)
    assert "wall_time_s" in s


async def test_eval_counts_failure_only_after_wait_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(run_eval, "build_provider", lambda settings: ThrottledFake(10**6, 60))
    monkeypatch.setattr(run_eval, "_sleep", fake_sleep)
    result = await run_eval.evaluate("fake", concurrency=1, limit=2, max_total_wait_s=200)
    s = result["summary"]
    assert s["errors"] == 2
    assert s["rate_limit_retries"] >= 2
    assert s["rate_limit_wait_s"] <= 200
    rows: list[dict[str, Any]] = result["rows"]
    assert all("gave up" in r["error"] for r in rows)
    json.dumps(result)  # report stays serialisable
