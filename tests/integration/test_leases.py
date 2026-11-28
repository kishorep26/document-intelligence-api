"""Regression tests for job leases: fenced writes, heartbeats, poison pills, loop resilience."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.config import Settings
from docai.db.models import ApiKey, Job, JobStatus, WebhookDelivery
from docai.llm.base import ClassifyResult, ExtractResult, LLMProvider
from docai.llm.fake import FakeProvider
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType
from docai.storage import LocalStorage
from docai.worker.queue import claim_next, requeue_stale
from docai.worker.runner import Worker, process_job
from tests.integration.conftest import submit, tiny_pdf


async def _only_job(sm: async_sessionmaker[AsyncSession]) -> Job:
    async with sm() as s:
        return (await s.execute(select(Job))).scalar_one()


async def test_stolen_lease_result_is_discarded(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    """Worker A's lease was reclaimed by B; A's late result must not overwrite B's job."""
    hook = "http://hooks.local/x"
    await submit(app_client, dataset["invoice_01"].render(), "i.pdf", webhook_url=hook)
    async with sessionmaker() as s:
        job_a = await claim_next(s, "worker-a")
    assert job_a is not None
    async with sessionmaker() as s:  # B reclaims after A's lock went stale
        await s.execute(update(Job).values(locked_by="worker-b", attempts=2))
        await s.commit()

    storage = LocalStorage(settings.storage_local_dir)
    await process_job(job_a, sessionmaker, storage, FakeProvider(), settings, "worker-a")

    job = await _only_job(sessionmaker)
    assert job.status == JobStatus.processing
    assert job.locked_by == "worker-b"
    assert job.result is None
    async with sessionmaker() as s:
        assert (await s.execute(select(WebhookDelivery))).first() is None


class SlowProvider:
    name = "slow"

    def __init__(self) -> None:
        self.inner = FakeProvider()

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        await asyncio.sleep(1.5)
        return await self.inner.classify(doc)

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        return await self.inner.extract(doc, doc_type)


async def test_heartbeat_keeps_long_jobs_leased(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    settings = settings.model_copy(update={"job_heartbeat_s": 0.1, "job_lock_timeout_s": 1})
    await submit(app_client, dataset["invoice_01"].render(), "i.pdf")
    provider: LLMProvider = SlowProvider()
    worker = Worker(settings, sessionmaker, LocalStorage(settings.storage_local_dir), provider)
    task = asyncio.create_task(worker.run_once())
    await asyncio.sleep(0.4)
    first = (await _only_job(sessionmaker)).locked_at
    await asyncio.sleep(0.3)
    second = (await _only_job(sessionmaker)).locked_at
    assert first is not None and second is not None and second > first
    assert await task
    assert (await _only_job(sessionmaker)).status == JobStatus.completed


async def test_poison_pill_fails_after_max_attempts(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """A job whose worker keeps dying must stop being retried."""
    await submit(app_client, tiny_pdf(), "x.pdf", webhook_url="http://hooks.local/x")
    for attempt in range(1, 4):
        async with sessionmaker() as s:
            job = await claim_next(s, f"dying-{attempt}")
            assert job is not None, attempt
            assert job.attempts == attempt
        async with sessionmaker() as s:
            await s.execute(update(Job).values(locked_at=datetime.now(UTC) - timedelta(hours=1)))
            await s.commit()
        async with sessionmaker() as s:
            await requeue_stale(s, lock_timeout_s=60)
    job = await _only_job(sessionmaker)
    assert job.status == JobStatus.failed
    assert "lease" in (job.error or "")
    async with sessionmaker() as s:
        events = [d.event for d in (await s.execute(select(WebhookDelivery))).scalars()]
    assert events == ["job.failed"]
    async with sessionmaker() as s:
        assert await claim_next(s, "w") is None


class ExplodingSessionmaker:
    """Fails the first N session openings, then delegates."""

    def __init__(self, inner: async_sessionmaker[AsyncSession], failures: int) -> None:
        self.inner, self.failures = inner, failures

    def __call__(self) -> AsyncSession:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("database restarting")
        return self.inner()


async def test_worker_loop_survives_errors(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    await submit(app_client, dataset["invoice_01"].render(), "i.pdf")
    flaky = ExplodingSessionmaker(sessionmaker, failures=2)
    worker = Worker(
        settings,
        flaky,  # type: ignore[arg-type]
        LocalStorage(settings.storage_local_dir),
        FakeProvider(),
    )
    loop = asyncio.create_task(worker._job_loop())
    for _ in range(100):
        await asyncio.sleep(0.05)
        if (await _only_job(sessionmaker)).status == JobStatus.completed:
            break
    worker.stop()
    await asyncio.wait_for(loop, 5)
    assert (await _only_job(sessionmaker)).status == JobStatus.completed


async def test_same_worker_id_but_older_attempt_cannot_write(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    """Slots in one process share a worker id; the attempt number fences them apart."""
    await submit(app_client, dataset["invoice_01"].render(), "i.pdf")
    async with sessionmaker() as s:
        old = await claim_next(s, "host:1")
    assert old is not None and old.attempts == 1
    async with sessionmaker() as s:  # lease expired and the same process reclaimed it
        await s.execute(update(Job).values(attempts=2))
        await s.commit()
    storage = LocalStorage(settings.storage_local_dir)
    await process_job(old, sessionmaker, storage, FakeProvider(), settings, "host:1")
    job = await _only_job(sessionmaker)
    assert job.status == JobStatus.processing and job.result is None
