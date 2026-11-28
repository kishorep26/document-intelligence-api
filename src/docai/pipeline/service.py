"""The extraction pipeline: prepare -> classify -> extract -> validate -> score -> route."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import anyio

from docai.core.telemetry import tracer
from docai.llm.base import LLMProvider, Usage
from docai.pipeline import confidence, validators
from docai.pipeline.preprocess import cpu_limiter, prepare
from docai.schemas.documents import DocType


@dataclass
class PipelineOutput:
    doc_type: DocType
    result: dict[str, Any]
    issues: list[validators.ValidationIssue]
    confidence: confidence.ConfidenceReport
    usage: Usage
    page_count: int


async def run_pipeline(
    provider: LLMProvider,
    data: bytes,
    filename: str,
    *,
    doc_type_hint: DocType | None = None,
    review_threshold: float = 0.8,
    max_image_side: int = 2000,
    max_pdf_pages: int = 50,
    prepare_timeout_s: float = 60,
    max_image_pixels: int = 40_000_000,
    preprocess_concurrency: int = 2,
) -> PipelineOutput:
    timings: dict[str, float] = {}

    def lap(stage: str, t0: float) -> None:
        timings[stage] = round((time.perf_counter() - t0) * 1000, 1)

    t0 = time.perf_counter()
    with tracer.start_as_current_span("pipeline.prepare"):
        # Image decoding/resizing and PDF parsing are CPU-bound: run them in a worker thread,
        # at most `preprocess_concurrency` at a time, under a cooperative deadline.
        deadline = time.monotonic() + prepare_timeout_s
        doc = await anyio.to_thread.run_sync(
            lambda: prepare(
                data, filename, max_image_side, max_pdf_pages, max_image_pixels, deadline
            ),
            limiter=cpu_limiter(preprocess_concurrency),
        )
    lap("prepare", t0)

    t0 = time.perf_counter()
    usage: Usage | None = None
    if doc_type_hint is not None:
        doc_type, class_conf, class_reason = doc_type_hint, 1.0, "provided by caller"
    else:
        with tracer.start_as_current_span("pipeline.classify"):
            c = await provider.classify(doc)
        doc_type, class_conf, class_reason = c.output.doc_type, c.output.confidence, c.output.reason
        usage = c.usage
    lap("classify", t0)

    t0 = time.perf_counter()
    with tracer.start_as_current_span("pipeline.extract") as span:
        span.set_attribute("docai.doc_type", doc_type.value)
        try:
            e = await provider.extract(doc, doc_type)
        except Exception as exc:
            exc.partial_usage = usage  # type: ignore[attr-defined]  # classify was paid for
            raise
    usage = e.usage if usage is None else usage + e.usage
    lap("extract", t0)

    t0 = time.perf_counter()
    with tracer.start_as_current_span("pipeline.validate"):
        issues = validators.validate(doc_type, e.output.data)
        report = confidence.score(
            doc_type,
            e.output.data,
            class_conf,
            e.output.uncertain_fields,
            issues,
            review_threshold,
        )
    lap("validate", t0)

    result = {
        "doc_type": doc_type.value,
        "data": e.output.data,
        "uncertain_fields": e.output.uncertain_fields,
        "notes": e.output.notes,
        "classification": {"confidence": class_conf, "reason": class_reason},
        "confidence": report.model_dump(),
        "timings_ms": timings,
        "input": {"media_type": doc.media_type, "pages": doc.page_count},
    }
    return PipelineOutput(doc_type, result, issues, report, usage, doc.page_count)
