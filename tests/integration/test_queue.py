from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.config import Settings
from docai.db.models import ApiKey, Job, JobStatus
from docai.llm.base import ClassifyResult, ExtractResult, LLMProvider, TransientLLMError
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType
from docai.storage import LocalStorage
from docai.worker.queue import claim_next, requeue_stale
from docai.worker.runner import Worker
from tests.integration.conftest import submit


class FlakyProvider:
    name = "flaky"

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        raise TransientLLMError("529 overloaded")

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        raise AssertionError("unreachable")


async def _job(s: AsyncSession) -> Job:
    return (await s.execute(select(Job))).scalar_one()


async def test_skip_locked_never_double_claims(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    for i in range(6):
        await submit(app_client, b"%PDF-1.4 " + bytes([i]), f"{i}.pdf")

    async def claim(worker_id: str) -> list[str]:
        got = []
        async with sessionmaker() as s:
            while job := await claim_next(s, worker_id):
                got.append(str(job.id))
        return got

    results = await asyncio.gather(*(claim(f"w{i}") for i in range(4)))
    claimed = [j for r in results for j in r]
    assert len(claimed) == 6 and len(set(claimed)) == 6


async def test_transient_errors_retry_then_fail(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    provider: LLMProvider = FlakyProvider()
    w = Worker(settings, sessionmaker, LocalStorage(settings.storage_local_dir), provider)
    await submit(app_client, dataset["invoice_01"].render(), "i.pdf")
    for attempt in range(1, settings.job_max_attempts + 1):
        assert await w.run_once()
        async with sessionmaker() as s:
            job = await _job(s)
            assert job.attempts == attempt
            if attempt < settings.job_max_attempts:
                assert job.status == JobStatus.queued
                assert job.run_after > datetime.now(UTC)
                job.run_after = datetime.now(UTC) - timedelta(seconds=1)  # fast-forward backoff
                await s.commit()
    async with sessionmaker() as s:
        job = await _job(s)
        assert job.status == JobStatus.failed
        assert "gave up" in (job.error or "")


async def test_stale_processing_jobs_are_requeued(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await submit(app_client, b"%PDF-1.4 x", "x.pdf")
    async with sessionmaker() as s:
        job = await claim_next(s, "dead-worker")
        assert job is not None
        job.locked_at = datetime.now(UTC) - timedelta(hours=1)
        await s.commit()
    async with sessionmaker() as s:
        assert await requeue_stale(s, lock_timeout_s=300) == 1
    async with sessionmaker() as s:
        assert (await _job(s)).status == JobStatus.queued


async def test_unreadable_pdf_fails_cleanly(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    job = (await submit(app_client, b"%PDF-1.4 truncated garbage", "bad.pdf")).json()
    await worker.run_once()
    body = (await app_client.get(f"/v1/jobs/{job['id']}")).json()
    assert body["status"] == "failed"
    assert "PDF" in body["error"]
