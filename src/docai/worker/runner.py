"""Worker process: claims jobs, runs the pipeline, writes results, enqueues webhooks."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
from datetime import UTC, datetime

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.config import Settings
from docai.core.logging import get_logger
from docai.db.models import Job, JobStatus
from docai.llm.base import LLMError, LLMProvider, TransientLLMError
from docai.pipeline.preprocess import PreprocessError
from docai.pipeline.service import run_pipeline
from docai.schemas.documents import DocType
from docai.storage import ObjectStorage
from docai.webhooks import delivery
from docai.worker.queue import claim_next, requeue_stale, retry_delay

log = get_logger(__name__)


async def process_job(
    job: Job,
    session: AsyncSession,
    storage: ObjectStorage,
    provider: LLMProvider,
    settings: Settings,
) -> None:
    """Run one claimed job to a terminal (or retry) state. ``job`` must belong to ``session``."""
    structlog.contextvars.bind_contextvars(job_id=str(job.id))
    try:
        data = await storage.get(job.document.storage_key)
        out = await run_pipeline(
            provider,
            data,
            job.document.filename,
            doc_type_hint=DocType(job.doc_type_hint) if job.doc_type_hint else None,
            review_threshold=settings.review_threshold,
            max_image_side=settings.max_image_side_px,
        )
    except TransientLLMError as exc:
        if job.attempts < job.max_attempts:
            job.status = JobStatus.queued
            job.run_after = datetime.now(UTC) + retry_delay(job.attempts)
            job.error = f"retrying: {exc}"
            job.locked_at = job.locked_by = None
            await session.commit()
            log.warning("job.retry", attempt=job.attempts, error=str(exc))
            return
        await _fail(session, job, f"gave up after {job.attempts} attempts: {exc}")
        return
    except (LLMError, PreprocessError) as exc:
        await _fail(session, job, str(exc))
        return
    except Exception as exc:  # defensive: never leave a job stuck in "processing"
        log.exception("job.crash")
        await _fail(session, job, f"internal error: {type(exc).__name__}")
        return

    job.doc_type = out.doc_type.value
    job.result = out.result
    job.validation = [i.model_dump() for i in out.issues]
    job.confidence = out.confidence.score
    job.llm_usage = out.usage.as_dict()
    job.error = None
    job.locked_at = job.locked_by = None
    job.document.page_count = out.page_count
    if out.confidence.needs_review:
        job.status = JobStatus.needs_review
        event = "job.needs_review"
    else:
        job.status = JobStatus.completed
        job.completed_at = datetime.now(UTC)
        event = "job.completed"
    delivery.enqueue(session, job, event)
    await session.commit()
    log.info(
        "job.done",
        status=job.status.value,
        doc_type=job.doc_type,
        confidence=job.confidence,
        latency_ms=out.usage.latency_ms,
        cost_usd=out.usage.cost_usd,
    )


async def _fail(session: AsyncSession, job: Job, message: str) -> None:
    job.status = JobStatus.failed
    job.error = message
    job.locked_at = job.locked_by = None
    job.completed_at = datetime.now(UTC)
    delivery.enqueue(session, job, "job.failed")
    await session.commit()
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

    async def _sleep(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), self.settings.worker_poll_interval_s)

    async def run_once(self) -> bool:
        """Claim and process at most one job. Returns True if a job was processed."""
        async with self.sessionmaker() as session:
            job = await claim_next(session, self.worker_id)
            if job is None:
                return False
            await process_job(job, session, self.storage, self.provider, self.settings)
            structlog.contextvars.clear_contextvars()
            return True

    async def _job_loop(self) -> None:
        while not self._stop.is_set():
            if not await self.run_once():
                await self._sleep()

    async def _maintenance_loop(self, client: httpx.AsyncClient) -> None:
        while not self._stop.is_set():
            async with self.sessionmaker() as session:
                if n := await requeue_stale(session, self.settings.job_lock_timeout_s):
                    log.warning("queue.requeued_stale", count=n)
            async with self.sessionmaker() as session:
                await delivery.deliver_due(
                    session,
                    client,
                    max_attempts=self.settings.webhook_max_attempts,
                    allow_private=self.settings.webhook_allow_private_hosts,
                )
            await self._sleep()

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
            tg.create_task(self._maintenance_loop(client))
        log.info("worker.stopped", worker_id=self.worker_id)
