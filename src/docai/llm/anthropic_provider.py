"""Anthropic Claude provider: vision + native PDF input + structured outputs.

Design notes
- One request per stage (classify, extract). Both requests are built to share a prefix
  (same system prompt, same document block marked with ``cache_control``, same ``effort``,
  because changing effort invalidates the cache) so the extract call *can* read the document
  from the prompt cache. Whether it does depends on the API (documents below the model's
  minimum cacheable length are never cached) and is not yet verified against the live API:
  check ``usage.cache_read_input_tokens`` on real jobs.
- Structured outputs (``output_config.format`` with the per-doc-type JSON Schema) constrain
  the reply. ``stop_reason`` is checked *before* the JSON is validated, so a truncated or
  refused response maps to ``LLMTruncated`` / ``LLMRefusal`` instead of a parse error.
- Claude Opus 5.5 always uses adaptive thinking; depth is controlled with ``effort``.
- Server-side refusal fallbacks are enabled (``fallbacks="default"``); if the whole chain
  still declines, the job fails with ``LLMRefusal`` instead of returning partial data. When a
  fallback model answers, ``usage.model`` names it and cost is reported as unknown unless that
  model is in ``PRICING``.
"""

from __future__ import annotations

import base64
import functools
import time
from typing import Any, TypeVar

import anthropic
from anthropic import AsyncAnthropic, omit
from anthropic.types.beta import BetaMessageParam, BetaOutputConfigParam
from pydantic import BaseModel, ValidationError

from docai.core.logging import get_logger
from docai.core.telemetry import tracer
from docai.llm.base import (
    ClassifyResult,
    Extraction,
    ExtractResult,
    LLMError,
    LLMRefusal,
    LLMTruncated,
    TransientLLMError,
    Usage,
)
from docai.llm.prompts import CLASSIFY_INSTRUCTION, SYSTEM, extract_instruction
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import EXTRACTION_ENVELOPES, Classification, DocType

# USD per million tokens: (input, output, cache read, 5-minute cache write).
PRICING: dict[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"

T = TypeVar("T", bound=BaseModel)
log = get_logger(__name__)


@functools.cache
def _schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema in the shape structured outputs expects (SDK helper, cached per model)."""
    return anthropic.transform_schema(model)


def estimate_cost(model: str, usage: Any) -> float | None:
    price = PRICING.get(model)
    if price is None:
        return None
    p_in, p_out, p_read, p_write = price
    cost = (
        usage.input_tokens * p_in
        + usage.output_tokens * p_out
        + (usage.cache_read_input_tokens or 0) * p_read
        + (usage.cache_creation_input_tokens or 0) * p_write
    ) / 1_000_000
    return round(float(cost), 6)


def document_block(doc: PreparedDocument) -> dict[str, Any]:
    data = base64.standard_b64encode(doc.data).decode("ascii")
    if doc.media_type == "application/pdf":
        block: dict[str, Any] = {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": data},
        }
    else:
        block = {
            "type": "image",
            "source": {"type": "base64", "media_type": doc.media_type, "data": data},
        }
    block["cache_control"] = {"type": "ephemeral"}
    return block


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self,
        model: str = "claude-opus-5-5",
        effort: str = "medium",
        max_tokens: int = 16000,
        server_fallbacks: bool = True,
        client: AsyncAnthropic | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.server_fallbacks = server_fallbacks
        self.client = client or AsyncAnthropic(timeout=timeout_s, max_retries=2)

    async def _call(
        self, doc: PreparedDocument, instruction: str, schema: type[T], stage: str
    ) -> tuple[T, Usage]:
        output_config: BetaOutputConfigParam = {
            "effort": self.effort,  # type: ignore[typeddict-item]
            "format": {"type": "json_schema", "schema": _schema(schema)},
        }
        content: list[Any] = [document_block(doc), {"type": "text", "text": instruction}]
        message: BetaMessageParam = {"role": "user", "content": content}
        started = time.perf_counter()
        with tracer.start_as_current_span(f"llm.{stage}") as span:
            span.set_attribute("llm.provider", self.name)
            span.set_attribute("llm.model", self.model)
            try:
                response = await self.client.beta.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=SYSTEM,
                    messages=[message],
                    output_config=output_config,
                    betas=[FALLBACK_BETA] if self.server_fallbacks else omit,
                    fallbacks="default" if self.server_fallbacks else omit,
                )
            except (anthropic.RateLimitError, anthropic.APIConnectionError) as exc:
                raise TransientLLMError(f"{type(exc).__name__}: {exc}") from exc
            except anthropic.APIStatusError as exc:
                if exc.status_code >= 500 or exc.status_code in (408, 409):
                    raise TransientLLMError(f"HTTP {exc.status_code}: {exc.message}") from exc
                raise LLMError(f"HTTP {exc.status_code}: {exc.message}") from exc

            latency = (time.perf_counter() - started) * 1000
            # Check why generation stopped before trusting the JSON.
            if response.stop_reason == "refusal":
                category = getattr(response.stop_details, "category", None)
                raise LLMRefusal(f"model declined the request (category={category})")
            if response.stop_reason == "max_tokens":
                raise LLMTruncated(
                    f"response hit max_tokens={self.max_tokens} before the JSON was complete"
                )
            text = next((b.text for b in response.content if b.type == "text"), None)
            if text is None:
                raise LLMError(f"no text output (stop_reason={response.stop_reason})")
            try:
                parsed = schema.model_validate_json(text)
            except ValidationError as exc:
                raise LLMError(
                    f"output did not match the {schema.__name__} schema: "
                    f"{exc.error_count()} error(s)"
                ) from exc
            if response.model not in PRICING:
                log.warning("llm.unpriced_model", model=response.model)

            u = response.usage
            usage = Usage(
                provider=self.name,
                model=response.model,
                input_tokens=u.input_tokens,
                output_tokens=u.output_tokens,
                cache_read_input_tokens=u.cache_read_input_tokens or 0,
                cache_creation_input_tokens=u.cache_creation_input_tokens or 0,
                latency_ms=round(latency, 1),
                cost_usd=estimate_cost(response.model, u),
                request_ids=[rid] if (rid := getattr(response, "_request_id", None)) else [],
            )
            span.set_attribute("llm.input_tokens", usage.input_tokens)
            span.set_attribute("llm.output_tokens", usage.output_tokens)
            span.set_attribute("llm.cache_read_tokens", usage.cache_read_input_tokens)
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
