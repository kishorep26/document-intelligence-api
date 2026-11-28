"""Worker process: claims jobs, runs the pipeline, writes results, enqueues webhooks."""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import signal
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.config import Settings
from docai.core.logging import get_logger
from docai.core.spend import BudgetExhausted, check_budget
from docai.db.models import Document, Job, JobStatus
from docai.llm.base import LLMError, LLMProvider, RateLimitedError, TransientLLMError
from docai.pipeline.preprocess import PreprocessError
from docai.pipeline.service import PipelineOutput, run_pipeline
from docai.schemas.documents import DocType
from docai.storage import ObjectStorage
from docai.webhooks import delivery
from docai.worker.queue import claim_next, fenced_update, heartbeat, requeue_stale, retry_delay

log = get_logger(__name__)


async def process_job(
    job: Job,
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    provider: LLMProvider,
    settings: Settings,
    worker_id: str,
) -> None:
    """Run one claimed job to a terminal (or retry) state.

    The lease is heartbeated while the pipeline runs; if it is lost the pipeline is
    cancelled. Every write is fenced on (status=processing, locked_by=worker_id), so a
    worker that lost its lease can never overwrite the job or emit webhooks.
    """
    structlog.contextvars.bind_contextvars(job_id=str(job.id))
    if settings.daily_budget_usd is not None:
        try:
            async with sessionmaker() as session:
                await check_budget(
                    session, settings.daily_budget_usd, settings.budget_in_flight_estimate_usd
                )
        except BudgetExhausted as exc:
            await _fail(sessionmaker, job, worker_id, str(exc))
            return
    pipeline = asyncio.create_task(_run(job, storage, provider, settings))
    lost = False
    while not pipeline.done():
        done, _ = await asyncio.wait({pipeline}, timeout=settings.job_heartbeat_s)
        if done:
            break
        try:
            async with sessionmaker() as session:
                alive = await heartbeat(session, job.id, worker_id, job.attempts)
        except Exception:
            log.exception("job.heartbeat_error")
            continue  # transient DB error: keep working, the next beat may succeed
        if not alive:
            lost = True
            pipeline.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pipeline
            break
    if lost:
        log.warning("job.lease_lost", worker_id=worker_id)
        return

    try:
        out = pipeline.result()
    except RateLimitedError as exc:
        if job.rate_limit_deferrals < settings.rate_limit_max_deferrals:
            await _defer_rate_limited(sessionmaker, job, worker_id, exc)
            return
        await _retry_or_fail(sessionmaker, job, worker_id, exc)
        return
    except TransientLLMError as exc:
        await _retry_or_fail(sessionmaker, job, worker_id, exc)
        return
    except (LLMError, PreprocessError) as exc:
        await _fail(sessionmaker, job, worker_id, str(exc), _partial_cost(exc))
        return
    except Exception as exc:  # defensive: never leave a job stuck in "processing"
        log.exception("job.crash")
        await _fail(sessionmaker, job, worker_id, f"internal error: {type(exc).__name__}")
        return

    now = datetime.now(UTC)
    needs_review = out.confidence.needs_review
    status = JobStatus.needs_review if needs_review else JobStatus.completed
    event = "job.needs_review" if needs_review else "job.completed"
    written = await _write(
        sessionmaker,
        job,
        worker_id,
        (event, status, out.doc_type.value, out.confidence.score),
        status=status,
        doc_type=out.doc_type.value,
        result=out.result,
        validation=[i.model_dump() for i in out.issues],
        confidence=out.confidence.score,
        llm_usage=out.usage.as_dict(),
        cost_usd=Job.cost_usd + out.usage.cost_usd,
        error=None,
        locked_at=None,
        locked_by=None,
        completed_at=None if needs_review else now,
        page_count=out.page_count,
    )
    if written:
        log.info(
            "job.done",
            status=status.value,
            doc_type=out.doc_type.value,
            confidence=out.confidence.score,
            latency_ms=out.usage.latency_ms,
            cost_usd=out.usage.cost_usd,
        )


async def _run(
    job: Job, storage: ObjectStorage, provider: LLMProvider, settings: Settings
) -> PipelineOutput:
    data = await storage.get(job.document.storage_key)
    return await run_pipeline(
        provider,
        data,
        job.document.filename,
        doc_type_hint=DocType(job.doc_type_hint) if job.doc_type_hint else None,
        review_threshold=settings.review_threshold,
        max_image_side=settings.max_image_side_px,
        max_pdf_pages=settings.max_pdf_pages,
        prepare_timeout_s=settings.prepare_timeout_s,
        max_image_pixels=settings.max_image_pixels,
        preprocess_concurrency=settings.preprocess_concurrency,
    )


async def _write(
    sessionmaker: async_sessionmaker[AsyncSession],
    job: Job,
    worker_id: str,
    webhook: tuple[str, JobStatus, str | None, float | None] | None,
    *,
    page_count: int | None = None,
    **values: Any,
) -> bool:
    """Fenced terminal write plus (optionally) its outbox row, in one transaction."""
    async with sessionmaker() as session:
        if not await fenced_update(session, job.id, worker_id, job.attempts, **values):
            await session.rollback()
            log.warning("job.lease_lost", worker_id=worker_id, phase="write")
            return False
        if page_count is not None:
            await session.execute(
                update(Document).where(Document.id == job.document_id).values(page_count=page_count)
            )
        if webhook is not None:
            event, status, doc_type, confidence = webhook
            delivery.enqueue_event(
                session,
                job_id=job.id,
                api_key_id=job.api_key_id,
                url=job.webhook_url,
                event=event,
                data={
                    "job_id": str(job.id),
                    "document_id": str(job.document_id),
                    "status": status.value,
                    "doc_type": doc_type,
                    "confidence": confidence,
                },
            )
        await session.commit()
        return True


async def _defer_rate_limited(
    sessionmaker: async_sessionmaker[AsyncSession],
    job: Job,
    worker_id: str,
    exc: RateLimitedError,
) -> None:
    """Put the job back until the provider's retry-after (+ up to 25% jitter, so a burst of
    throttled jobs doesn't retry in lockstep). The attempt is handed back: the model never
    ran."""
    wait = exc.retry_after_s * random.uniform(1.0, 1.25)
    await _write(
        sessionmaker,
        job,
        worker_id,
        None,
        cost_usd=Job.cost_usd + _partial_cost(exc),
        status=JobStatus.queued,
        run_after=datetime.now(UTC) + timedelta(seconds=wait),
        attempts=job.attempts - 1,
        rate_limit_deferrals=Job.rate_limit_deferrals + 1,
        error=f"rate limited by the LLM provider; retrying in {wait:.0f}s",
        locked_at=None,
        locked_by=None,
    )
    log.warning(
        "job.rate_limited", retry_in_s=round(wait, 1), deferrals=job.rate_limit_deferrals + 1
    )


async def _retry_or_fail(
    sessionmaker: async_sessionmaker[AsyncSession],
    job: Job,
    worker_id: str,
    exc: TransientLLMError,
) -> None:
    if job.attempts < job.max_attempts:
        await _write(
            sessionmaker,
            job,
            worker_id,
            None,
            cost_usd=Job.cost_usd + _partial_cost(exc),
            status=JobStatus.queued,
            run_after=datetime.now(UTC) + retry_delay(job.attempts),
            error=f"retrying: {exc}",
            locked_at=None,
            locked_by=None,
        )
        log.warning("job.retry", attempt=job.attempts, error=str(exc))
        return
    await _fail(
        sessionmaker,
        job,
        worker_id,
        f"gave up after {job.attempts} attempts: {exc}",
        _partial_cost(exc),
    )


def _partial_cost(exc: BaseException) -> float:
    """LLM spend already incurred before the pipeline failed (e.g. classify ran, extract
    failed). Recorded so the daily budget sees it."""
    usage = getattr(exc, "partial_usage", None)
    return float(usage.cost_usd) if usage is not None else 0.0


async def _fail(
    sessionmaker: async_sessionmaker[AsyncSession],
    job: Job,
    worker_id: str,
    message: str,
    spent_usd: float = 0.0,
) -> None:
    if await _write(
        sessionmaker,
        job,
        worker_id,
        ("job.failed", JobStatus.failed, job.doc_type, job.confidence),
        status=JobStatus.failed,
        error=message,
        cost_usd=Job.cost_usd + spent_usd,
        locked_at=None,
        locked_by=None,
        completed_at=datetime.now(UTC),
    ):
        log.warning("job.failed", error=message)


class Worker:
    def __init__(
        self,
        settings: Settings,
        sessionmaker: async_sessionmaker[AsyncSession],
        storage: ObjectStorage,
        provider: LLMProvider,
    ) -> None:
        self.settings = settings
        self.sessionmaker = sessionmaker
        self.storage = storage
        self.provider = provider
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}"
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def _sleep(self, seconds: float | None = None) -> None:
        delay = self.settings.worker_poll_interval_s if seconds is None else seconds
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), delay)

    async def run_once(self) -> bool:
        """Claim and process at most one job. Returns True if a job was processed."""
        async with self.sessionmaker() as session:
            job = await claim_next(session, self.worker_id)
        if job is None:
            return False
        try:
            await process_job(
                job, self.sessionmaker, self.storage, self.provider, self.settings, self.worker_id
            )
        finally:
            structlog.contextvars.clear_contextvars()
        return True

    async def _guarded(self, name: str, step: Callable[[], Awaitable[bool]]) -> None:
        """Run ``step`` until stopped. An exception is logged and backed off, never fatal."""
        failures = 0
        while not self._stop.is_set():
            try:
                busy = await step()
                failures = 0
            except Exception:
                failures += 1
                if failures <= 5 or failures % 100 == 0:  # don't flood logs in an outage
                    log.exception("worker.loop_error", loop=name, consecutive_failures=failures)
                backoff = self.settings.worker_poll_interval_s * 2 ** min(failures, 8)
                await self._sleep(min(backoff, 30.0))
                continue
            if not busy:
                await self._sleep()

    async def _maintenance(self, client: httpx.AsyncClient) -> bool:
        async with self.sessionmaker() as session:
            if n := await requeue_stale(session, self.settings.job_lock_timeout_s):
                log.warning("queue.reclaimed_stale", count=n)
        sent = await delivery.deliver_due(
            self.sessionmaker,
            client,
            max_attempts=self.settings.webhook_max_attempts,
            allow_private=self.settings.webhook_allow_private_hosts,
        )
        return sent > 0

    async def _job_loop(self) -> None:
        await self._guarded("jobs", self.run_once)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stop)
        log.info(
            "worker.start",
            worker_id=self.worker_id,
            concurrency=self.settings.worker_concurrency,
            provider=self.provider.name,
        )
        async with (
            httpx.AsyncClient(
                timeout=self.settings.webhook_timeout_s, follow_redirects=False
            ) as client,
            asyncio.TaskGroup() as tg,
        ):
            for _ in range(self.settings.worker_concurrency):
                tg.create_task(self._job_loop())
            tg.create_task(self._guarded("maintenance", lambda: self._maintenance(client)))
        log.info("worker.stopped", worker_id=self.worker_id)
