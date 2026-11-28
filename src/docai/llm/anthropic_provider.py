"""Anthropic Claude provider: vision + native PDF input + structured outputs.

Design notes
- One request per stage (classify, extract), each constrained by structured outputs
  (``output_config.format`` with the per-doc-type JSON Schema). ``stop_reason`` is checked
  *before* the JSON is validated, so a truncated or refused response maps to
  ``LLMTruncated`` / ``LLMRefusal`` instead of a parse error.
- No prompt caching: the two calls send different output schemas, which invalidates a shared
  prefix, so a ``cache_control`` breakpoint would pay the cache-write premium twice for no
  read. (Merging the two stages into one call is the way to cut the duplicated document
  tokens; see the README.)
- Claude Opus 5.5 always uses adaptive thinking; depth is controlled with ``effort``.
- Server-side refusal fallbacks are enabled where the model supports them (not on Claude
  Haiku 5.5). If a fallback model answers, ``usage.iterations`` is summed per model so the
  cost reflects what actually ran; a model we have no price for is charged at the worst-case
  rate and flagged.
- The SDK does **not** retry (``max_retries=0``): a retried request is billed again, and the
  worker already retries transient failures at the job level (``DOCAI_JOB_MAX_ATTEMPTS``).
  Timeouts are not retried at all, because a timed-out generation may still be billed.
- Error text from the API is logged, never copied into ``job.error`` (which API clients see).
"""

from __future__ import annotations

import base64
import functools
import time
from typing import Any, TypeVar

import anthropic
from anthropic import AsyncAnthropic, omit
from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaOutputConfigParam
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
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import EXTRACTION_ENVELOPES, Classification, DocType

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models with no server-side refusal fallback.
NO_SERVER_FALLBACK = frozenset({"claude-haiku-5-5"})

T = TypeVar("T", bound=BaseModel)
log = get_logger(__name__)


@functools.cache
def _schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema in the shape structured outputs expects (SDK helper, cached per model)."""
    return anthropic.transform_schema(model)


def usage_from_response(response: BetaMessage, requested_model: str) -> Usage:
    """Tokens and cost, per model when a server-side fallback produced extra iterations."""
    u = response.usage
    parts: list[tuple[str, int, int, int, int]] = []
    for it in u.iterations or []:
        if it.type in ("message", "fallback_message"):
            model = getattr(it, "model", None) or requested_model
            parts.append(
                (
                    str(model),
                    it.input_tokens,
                    it.output_tokens,
                    it.cache_read_input_tokens,
                    it.cache_creation_input_tokens,
                )
            )
    if not parts:
        parts = [
            (
                response.model,
                u.input_tokens,
                u.output_tokens,
                u.cache_read_input_tokens or 0,
                u.cache_creation_input_tokens or 0,
            )
        ]
    total_cost, upper_bound = 0.0, False
    for model, inp, out, read, write in parts:
        price, known = pricing.anthropic_price(model, inp + read + write)
        if not known:
            upper_bound = True
            log.warning("llm.unpriced_model", model=model, charged_as="worst_case")
        total_cost += pricing.cost(price, inp, out, read, write)
    return Usage(
        provider="anthropic",
        model=response.model,
        input_tokens=sum(p[1] for p in parts),
        output_tokens=sum(p[2] for p in parts),
        cache_read_input_tokens=sum(p[3] for p in parts),
        cache_creation_input_tokens=sum(p[4] for p in parts),
        cost_usd=round(total_cost, 6),
        cost_is_upper_bound=upper_bound,
        request_ids=[rid] if (rid := getattr(response, "_request_id", None)) else [],
    )


def document_block(doc: PreparedDocument) -> dict[str, Any]:
    data = base64.standard_b64encode(doc.data).decode("ascii")
    if doc.media_type == "application/pdf":
        return {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": data},
        }
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": doc.media_type, "data": data},
    }


def _status_error(exc: anthropic.APIStatusError) -> LLMError:
    """Map an HTTP error to a retryable/permanent error with a client-safe message."""
    log.warning(
        "llm.http_error",
        status=exc.status_code,
        request_id=exc.request_id,
        error=exc.message,
    )
    safe = f"LLM provider returned HTTP {exc.status_code} (request id {exc.request_id})"
    if exc.status_code == 429:
        wait = retry_after_seconds(exc.response.headers)
        return RateLimitedError(f"rate limited by the LLM provider; retry in {wait:.0f}s", wait)
    if exc.status_code >= 500 or exc.status_code in (408, 409):
        return TransientLLMError(safe)
    return LLMError(safe)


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
        self.server_fallbacks = server_fallbacks and model not in NO_SERVER_FALLBACK
        self.client = client or AsyncAnthropic(timeout=timeout_s, max_retries=0)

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
            except anthropic.APITimeoutError as exc:
                # Not retried: the generation may have run (and been billed) server-side.
                raise LLMError("LLM request timed out") from exc
            except anthropic.APIConnectionError as exc:
                raise TransientLLMError("could not reach the LLM provider") from exc
            except anthropic.APIStatusError as exc:
                raise _status_error(exc) from exc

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

            usage = usage_from_response(response, self.model)
            usage.latency_ms = round(latency, 1)
            span.set_attribute("llm.input_tokens", usage.input_tokens)
            span.set_attribute("llm.output_tokens", usage.output_tokens)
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
