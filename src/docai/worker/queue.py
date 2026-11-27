"""Postgres-backed job queue (``SELECT ... FOR UPDATE SKIP LOCKED``).

Why Postgres instead of Redis/arq: jobs, results and the queue live in one transactional
store, so a job can never be "done" in the queue but missing in the database (or vice
versa), and there is one less service to run. Throughput is ample for document workloads
where each job spends seconds in an LLM call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from docai.db.models import Job, JobStatus


async def claim_next(session: AsyncSession, worker_id: str) -> Job | None:
    """Atomically claim one runnable job. Commits the claim before returning."""
    now = datetime.now(UTC)
    job = (
        await session.execute(
            select(Job)
            .where(Job.status == JobStatus.queued, Job.run_after <= now)
            .order_by(Job.run_after, Job.created_at)
            .limit(1)
            .with_for_update(skip_locked=True, of=Job)
        )
    ).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None
    job.status = JobStatus.processing
    job.attempts += 1
    job.locked_at = now
    job.locked_by = worker_id
    await session.commit()
    return job


async def requeue_stale(session: AsyncSession, lock_timeout_s: int) -> int:
    """Return jobs whose worker died mid-flight (lock older than the timeout) to the queue."""
    cutoff = datetime.now(UTC) - timedelta(seconds=lock_timeout_s)
    result = await session.execute(
        update(Job)
        .where(
            Job.status == JobStatus.processing,
            or_(Job.locked_at.is_(None), Job.locked_at < cutoff),
        )
        .values(status=JobStatus.queued, locked_at=None, locked_by=None)
    )
    await session.commit()
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def retry_delay(attempt: int) -> timedelta:
    return timedelta(seconds=min(5 * 3 ** (attempt - 1), 600))
