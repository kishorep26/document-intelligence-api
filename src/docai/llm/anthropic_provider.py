"""Anthropic Claude provider: vision + native PDF input + structured outputs.

Design notes
- One request per stage (classify, extract). Both requests share an identical prefix
  (system prompt, then the document block marked with ``cache_control``) so the second call
  can read the document from the prompt cache instead of paying for it twice. Whether it hit
  is visible in ``usage.cache_read_input_tokens`` on every job.
- Structured outputs (``messages.parse`` with a Pydantic type) constrain the reply to the
  per-doc-type JSON Schema, and the SDK validates it back into the Pydantic model.
- Claude Opus 5.5 always uses adaptive thinking; depth is controlled with ``effort``
  (low for classification, medium for extraction by default).
- Server-side refusal fallbacks are enabled (``fallbacks="default"``); if the whole chain
  still declines, the job fails with ``LLMRefusal`` instead of returning partial data.
"""

from __future__ import annotations

import base64
import time
from typing import Any, TypeVar

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types.beta import BetaMessageParam
from pydantic import BaseModel

from docai.core.telemetry import tracer
from docai.llm.base import (
    ClassifyResult,
    Extraction,
    ExtractResult,
    LLMError,
    LLMRefusal,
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
        classify_effort: str = "low",
        extract_effort: str = "medium",
        server_fallbacks: bool = True,
        client: AsyncAnthropic | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.model = model
        self.classify_effort = classify_effort
        self.extract_effort = extract_effort
        self.server_fallbacks = server_fallbacks
        self.client = client or AsyncAnthropic(timeout=timeout_s, max_retries=2)

    async def _call(
        self, doc: PreparedDocument, instruction: str, schema: type[T], effort: str, stage: str
    ) -> tuple[T, Usage]:
        kwargs: dict[str, Any] = {}
        if self.server_fallbacks:
            kwargs = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        content: list[Any] = [document_block(doc), {"type": "text", "text": instruction}]
        message: BetaMessageParam = {"role": "user", "content": content}
        started = time.perf_counter()
        with tracer.start_as_current_span(f"llm.{stage}") as span:
            span.set_attribute("llm.provider", self.name)
            span.set_attribute("llm.model", self.model)
            try:
                response = await self.client.beta.messages.parse(
                    model=self.model,
                    max_tokens=16000,
                    system=SYSTEM,
                    messages=[message],
                    output_format=schema,
                    output_config={"effort": effort},  # type: ignore[arg-type]
                    **kwargs,
                )
            except (anthropic.RateLimitError, anthropic.APIConnectionError) as exc:
                raise TransientLLMError(f"{type(exc).__name__}: {exc}") from exc
            except anthropic.APIStatusError as exc:
                if exc.status_code >= 500 or exc.status_code in (408, 409):
                    raise TransientLLMError(f"HTTP {exc.status_code}: {exc.message}") from exc
                raise LLMError(f"HTTP {exc.status_code}: {exc.message}") from exc

            latency = (time.perf_counter() - started) * 1000
            if response.stop_reason == "refusal":
                category = getattr(response.stop_details, "category", None)
                raise LLMRefusal(f"model declined the request (category={category})")
            if response.stop_reason == "max_tokens":
                raise LLMError("response truncated at max_tokens")
            parsed = response.parsed_output
            if parsed is None:
                raise LLMError(f"no structured output (stop_reason={response.stop_reason})")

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
        out, usage = await self._call(
            doc, CLASSIFY_INSTRUCTION, Classification, self.classify_effort, "classify"
        )
        return ClassifyResult(out, usage)

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        envelope = EXTRACTION_ENVELOPES[doc_type]
        out, usage = await self._call(
            doc, extract_instruction(doc_type), envelope, self.extract_effort, "extract"
        )
        dumped = out.model_dump(mode="json")
        return ExtractResult(
            Extraction(dumped["data"], dumped["uncertain_fields"], dumped["notes"]), usage
        )
