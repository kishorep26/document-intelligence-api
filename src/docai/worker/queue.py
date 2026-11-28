"""Postgres-backed job queue (``SELECT ... FOR UPDATE SKIP LOCKED``) with leases.

Why Postgres instead of Redis/arq: jobs, results and the queue live in one transactional
store, so a job can never be "done" in the queue but missing in the database (or vice
versa), and there is one less service to run. Throughput is ample for document workloads
where each job spends seconds in an LLM call.

Lease protocol
- ``claim_next`` sets ``status=processing``, ``locked_by=<worker>``, ``locked_at=now`` and
  increments ``attempts``.
- The owning worker heartbeats ``locked_at`` while it works (``heartbeat``).
- Every write the worker makes afterwards is *fenced*: it only applies while the row is
  still ``processing`` and ``locked_by`` is that worker (``fenced_update``). If another worker
  has reclaimed the job, the write matches zero rows and the stale result is discarded.
- ``requeue_stale`` reclaims jobs whose heartbeat stopped; a job that has used up
  ``max_attempts`` is failed instead of being retried forever.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from docai.db.models import Job, JobStatus
from docai.webhooks import delivery


async def claim_next(session: AsyncSession, worker_id: str) -> Job | None:
    """Atomically claim one runnable job. Commits the claim before returning."""
    now = datetime.now(UTC)
    job = (
        await session.execute(
            select(Job)
            .where(
                Job.status == JobStatus.queued,
                Job.run_after <= now,
                Job.attempts < Job.max_attempts,
            )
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


async def claim_job(
    session: AsyncSession, job_id: uuid.UUID, worker_id: str, lock_timeout_s: float
) -> Job | None:
    """Claim one specific job for inline (serverless) processing.

    Claimable: queued and due, or processing with an expired lease (its function instance
    was killed, e.g. at the platform's duration limit). An expired lease on the last attempt
    fails the job instead. Returns None when the job is not claimable right now (finished,
    or another request holds a live lease). Commits.
    """
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=lock_timeout_s)
    job = (
        await session.execute(
            select(Job)
            .where(Job.id == job_id)
            .where(
                ((Job.status == JobStatus.queued) & (Job.run_after <= now))
                | ((Job.status == JobStatus.processing) & (Job.locked_at < cutoff))
            )
            .with_for_update(skip_locked=True, of=Job)
        )
    ).scalar_one_or_none()
    if job is None:
        await session.rollback()
        return None
    if job.attempts >= job.max_attempts:
        job.status = JobStatus.failed
        job.error = f"lease lost on attempt {job.attempts}/{job.max_attempts}"
        job.locked_at = job.locked_by = None
        job.completed_at = now
        delivery.enqueue(session, job, "job.failed")
        await session.commit()
        return None
    job.status = JobStatus.processing
    job.attempts += 1
    job.locked_at = now
    job.locked_by = worker_id
    await session.commit()
    return job


def _owned(job_id: uuid.UUID, worker_id: str, attempt: int) -> Any:
    # `attempt` matters because one process runs several job slots under the same worker id:
    # if a lease expires and the *same* process reclaims the job, only the newer attempt may
    # write.
    return (
        (Job.id == job_id)
        & (Job.locked_by == worker_id)
        & (Job.attempts == attempt)
        & (Job.status == JobStatus.processing)
    )


async def fenced_update(
    session: AsyncSession, job_id: uuid.UUID, worker_id: str, attempt: int, **values: Any
) -> bool:
    """Apply ``values`` only if this lease (worker + attempt) is still current. No commit."""
    result = await session.execute(
        update(Job).where(_owned(job_id, worker_id, attempt)).values(**values)
    )
    return _rowcount(result) == 1


async def heartbeat(session: AsyncSession, job_id: uuid.UUID, worker_id: str, attempt: int) -> bool:
    """Extend the lease. Returns False if the lease has been lost."""
    ok = await fenced_update(session, job_id, worker_id, attempt, locked_at=datetime.now(UTC))
    await session.commit()
    return ok


async def requeue_stale(session: AsyncSession, lock_timeout_s: float) -> int:
    """Reclaim jobs whose worker stopped heartbeating. Returns the number of jobs touched.

    Jobs with attempts left go back to the queue; jobs that have used every attempt are
    failed (and a ``job.failed`` webhook is queued) so a poison pill cannot loop forever.
    """
    cutoff = datetime.now(UTC) - timedelta(seconds=lock_timeout_s)
    stale = list(
        (
            await session.execute(
                select(Job)
                .where(Job.status == JobStatus.processing, Job.locked_at < cutoff)
                .with_for_update(skip_locked=True, of=Job)
            )
        ).scalars()
    )
    now = datetime.now(UTC)
    for job in stale:
        lost_by = job.locked_by
        job.locked_at = job.locked_by = None
        if job.attempts >= job.max_attempts:
            job.status = JobStatus.failed
            job.error = f"worker lost its lease on attempt {job.attempts}/{job.max_attempts}"
            job.completed_at = now
            delivery.enqueue(session, job, "job.failed")
        else:
            job.status = JobStatus.queued
            job.error = f"requeued: lease held by {lost_by} expired"
    await session.commit()
    return len(stale)


def retry_delay(attempt: int) -> timedelta:
    return timedelta(seconds=min(5 * 3 ** (attempt - 1), 600))


def _rowcount(result: Any) -> int:
    return int(result.rowcount) if isinstance(result, CursorResult) else 0
