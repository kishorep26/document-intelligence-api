"""Provider-agnostic LLM interface used by the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import Classification, DocType


class LLMError(Exception):
    """Permanent failure: retrying the same request will not help."""


class TransientLLMError(LLMError):
    """Rate limits, timeouts, 5xx, connection errors: safe to retry with backoff."""


class RateLimitedError(TransientLLMError):
    """The provider throttled us (HTTP 429). ``retry_after_s`` is how long it asked us to wait
    (from its headers), so callers can wait exactly that long instead of guessing."""

    def __init__(self, message: str, retry_after_s: float) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class LLMRefusal(LLMError):
    """The model declined the request (stop_reason == "refusal")."""


class LLMTruncated(LLMError):
    """The response hit max_tokens before the structured output was complete."""


@dataclass
class Usage:
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    latency_ms: float = 0.0
    # Always a number so budgets can be enforced. When any part was priced at the worst-case
    # rate (unknown model), cost_is_upper_bound is True.
    cost_usd: float = 0.0
    cost_is_upper_bound: bool = False
    request_ids: list[str] = field(default_factory=list)

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            provider=self.provider,
            model=self.model if self.model == other.model else f"{self.model}+{other.model}",
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens
            + other.cache_creation_input_tokens,
            latency_ms=round(self.latency_ms + other.latency_ms, 1),
            cost_usd=round(self.cost_usd + other.cost_usd, 6),
            cost_is_upper_bound=self.cost_is_upper_bound or other.cost_is_upper_bound,
            request_ids=[*self.request_ids, *other.request_ids],
        )

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class Extraction:
    data: dict[str, Any]
    uncertain_fields: list[str]
    notes: str | None


@dataclass
class ClassifyResult:
    output: Classification
    usage: Usage


@dataclass
class ExtractResult:
    output: Extraction
    usage: Usage


class LLMProvider(Protocol):
    name: str

    async def classify(self, doc: PreparedDocument) -> ClassifyResult: ...

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult: ...
