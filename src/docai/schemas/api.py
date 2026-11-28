"""Public API request/response models."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from docai.db.models import Job, JobStatus, ReviewDecision
from docai.schemas.documents import DocType


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    page_count: int
    created_at: datetime


class ReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    decision: ReviewDecision
    reviewer: str
    comment: str | None
    created_at: datetime


class JobOut(BaseModel):
    id: uuid.UUID
    status: JobStatus
    doc_type: str | None = Field(description="Detected (or caller-provided) document type")
    doc_type_hint: str | None
    confidence: float | None
    result: dict[str, Any] | None = Field(
        description="Extracted data, uncertain fields, confidence breakdown and stage timings"
    )
    validation: list[dict[str, Any]] | None = Field(description="Business-rule issues")
    usage: dict[str, Any] | None = Field(description="LLM tokens, latency and estimated cost")
    error: str | None
    attempts: int
    cached: bool = Field(False, description="Result reused from an identical sample document")
    next_attempt_at: datetime | None = Field(
        None, description="When a queued job will be retried (e.g. after a provider rate limit)"
    )
    webhook_url: str | None
    document: DocumentOut
    reviews: list[ReviewOut]
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None

    @classmethod
    def from_job(cls, job: Job) -> JobOut:
        return cls(
            id=job.id,
            status=job.status,
            doc_type=job.doc_type,
            doc_type_hint=job.doc_type_hint,
            confidence=job.confidence,
            result=job.result,
            validation=job.validation,
            usage=job.llm_usage,
            error=job.error,
            attempts=job.attempts,
            cached=job.cached_from is not None,
            next_attempt_at=(
                job.run_after
                if job.status == JobStatus.queued and job.run_after > datetime.now(UTC)
                else None
            ),
            webhook_url=job.webhook_url,
            document=DocumentOut.model_validate(job.document),
            reviews=[ReviewOut.model_validate(r) for r in job.reviews],
            created_at=job.created_at,
            updated_at=job.updated_at,
            completed_at=job.completed_at,
        )


class JobList(BaseModel):
    items: list[JobOut]
    next_cursor: str | None


class ReviewIn(BaseModel):
    decision: ReviewDecision
    reviewer: str = Field(min_length=1, max_length=100)
    corrected_data: dict[str, Any] | None = Field(
        None, description="Required when decision=correct: full data object for the doc type"
    )
    doc_type: DocType | None = Field(None, description="Optionally re-label the document type")
    comment: str | None = Field(None, max_length=2000)


class ApiError(BaseModel):
    error: str
    detail: Any = None
