"""OpenAI-compatible chat-completions provider (default target: Groq's free tier).

This exists so the public demo can run without paid LLM credits. Claude remains the primary,
documented provider; this one is a lower-capability fallback with important limits:

- Images only. Groq's vision models accept images, not PDFs, so a PDF is sent as its text
  layer; a scanned PDF (no text layer) fails with a clear error.
- Structured output uses ``response_format: json_schema`` with ``strict: true``, which on
  Groq requires every property to be listed in ``required`` (nullable fields stay nullable).
- No server-side fallbacks, no prompt caching.
- Prices: set ``DOCAI_OPENAI_COMPAT_PRICE_IN/OUT`` (USD per million tokens). Unset means
  unknown, which the budget charges at the worst-case rate.
"""

from __future__ import annotations

import base64
import copy
import functools
import io
import time
from typing import Any, TypeVar

import anyio
import httpx
from PIL import Image
from pydantic import BaseModel, ValidationError

from docai.core.logging import get_logger
from docai.core.telemetry import tracer
from docai.llm import pricing
from docai.llm.base import (
    ClassifyResult,
    Extraction,
    ExtractResult,
    LLMError,
    LLMRefusal,
    LLMTruncated,
    RateLimitedError,
    TransientLLMError,
    Usage,
)
from docai.llm.prompts import CLASSIFY_INSTRUCTION, SYSTEM, extract_instruction
from docai.llm.ratelimit import retry_after_seconds
from docai.pipeline.preprocess import PreparedDocument, open_image
from docai.schemas.documents import EXTRACTION_ENVELOPES, Classification, DocType

T = TypeVar("T", bound=BaseModel)
log = get_logger(__name__)
MAX_IMAGE_SIDE = 1600
MAX_TEXT_CHARS = 30_000


def _strictify(node: Any) -> Any:
    """Make a Pydantic JSON Schema acceptable to strict mode: every property required,
    additionalProperties false everywhere, no defaults."""
    if isinstance(node, dict):
        node = {k: _strictify(v) for k, v in node.items() if k != "default"}
        if node.get("type") == "object" and "properties" in node:
            node["required"] = list(node["properties"])
            node["additionalProperties"] = False
        return node
    if isinstance(node, list):
        return [_strictify(v) for v in node]
    return node


@functools.cache
def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    result: dict[str, Any] = _strictify(copy.deepcopy(model.model_json_schema()))
    return result


def _jpeg_data_uri(data: bytes) -> str:
    img = open_image(data)
    if img.mode != "RGB":
        img = img.convert("RGB")
    img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.standard_b64encode(out.getvalue()).decode()


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(
        self,
        api_key: str,
        model: str = "qwen/qwen3.8-27b",
        base_url: str = "https://api.groq.com/openai/v1",
        max_tokens: int = 4096,
        timeout_s: float = 60.0,
        price_in: float | None = None,
        price_out: float | None = None,
        unknown_price: pricing.Price = pricing.WORST_CASE,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self.max_tokens = max_tokens
        known = price_in is not None and price_out is not None
        self.price = pricing.Price(price_in or 0.0, price_out or 0.0) if known else unknown_price
        self.price_known = known
        self.client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout_s,
        )

    async def _content(self, doc: PreparedDocument, instruction: str) -> list[dict[str, Any]]:
        if doc.media_type == "application/pdf":
            if not doc.text_layer:
                raise LLMError(
                    "this provider cannot read scanned PDFs (no text layer); "
                    "upload an image or use the Anthropic provider"
                )
            text = doc.text_layer[:MAX_TEXT_CHARS]
            return [
                {
                    "type": "text",
                    "text": f"<document_text>\n{text}\n</document_text>\n\n{instruction}",
                }
            ]
        uri = await anyio.to_thread.run_sync(lambda: _jpeg_data_uri(doc.data))
        return [
            {"type": "image_url", "image_url": {"url": uri}},
            {"type": "text", "text": instruction},
        ]

    async def _call(
        self, doc: PreparedDocument, instruction: str, schema: type[T], stage: str
    ) -> tuple[T, Usage]:
        body = {
            "model": self.model,
            "max_completion_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": await self._content(doc, instruction)},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": strict_schema(schema),
                },
            },
        }
        started = time.perf_counter()
        with tracer.start_as_current_span(f"llm.{stage}") as span:
            span.set_attribute("llm.provider", self.name)
            span.set_attribute("llm.model", self.model)
            try:
                resp = await self.client.post("/chat/completions", json=body)
            except httpx.TimeoutException as exc:
                raise LLMError("LLM request timed out") from exc
            except httpx.HTTPError as exc:
                raise TransientLLMError("could not reach the LLM provider") from exc
            if resp.status_code == 429:
                wait = retry_after_seconds(resp.headers)
                log.warning("llm.rate_limited", retry_after_s=wait, body=resp.text[:300])
                raise RateLimitedError(
                    f"rate limited by the LLM provider; retry in {wait:.0f}s", wait
                )
            if resp.status_code >= 400:
                log.warning("llm.http_error", status=resp.status_code, body=resp.text[:500])
                safe = f"LLM provider returned HTTP {resp.status_code}"
                if resp.status_code >= 500 or resp.status_code in (408, 409):
                    raise TransientLLMError(safe)
                raise LLMError(safe)
            try:
                payload = resp.json()
                choice = payload["choices"][0]
                message = choice["message"]
            except (ValueError, KeyError, IndexError) as exc:
                raise LLMError("malformed response from the LLM provider") from exc

            finish = choice.get("finish_reason")
            if finish == "content_filter" or message.get("refusal"):
                raise LLMRefusal("model declined the request")
            if finish == "length":
                raise LLMTruncated(
                    f"response hit max_tokens={self.max_tokens} before the JSON was complete"
                )
            try:
                parsed = schema.model_validate_json(message.get("content") or "")
            except ValidationError as exc:
                raise LLMError(
                    f"output did not match the {schema.__name__} schema: "
                    f"{exc.error_count()} error(s)"
                ) from exc

            u = payload.get("usage") or {}
            inp, out = int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0))
            usage = Usage(
                provider=self.name,
                model=str(payload.get("model") or self.model),
                input_tokens=inp,
                output_tokens=out,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                cost_usd=pricing.cost(self.price, inp, out),
                cost_is_upper_bound=not self.price_known,
                request_ids=[str(payload["id"])] if payload.get("id") else [],
            )
            span.set_attribute("llm.input_tokens", inp)
            span.set_attribute("llm.output_tokens", out)
            return parsed, usage

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        out, usage = await self._call(doc, CLASSIFY_INSTRUCTION, Classification, "classify")
        return ClassifyResult(out, usage)

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        envelope = EXTRACTION_ENVELOPES[doc_type]
        out, usage = await self._call(doc, extract_instruction(doc_type), envelope, "extract")
        dumped = out.model_dump(mode="json")
        return ExtractResult(
            Extraction(dumped["data"], dumped["uncertain_fields"], dumped["notes"]), usage
        )
