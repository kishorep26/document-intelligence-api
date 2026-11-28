"""Inline (serverless) processing and the scheduled sweep.

On a serverless host there is no long-running worker. Instead:

- ``POST /v1/jobs/{id}/process`` claims the job under the same lease/fencing protocol the
  worker uses and runs the pipeline inside the request (well under the platform's duration
  limit: small page caps, bounded LLM timeouts). The playground calls it right after upload.
- If that request dies (instance killed, client gone), the lease stops being heartbeated and
  expires; the next ``process`` call for the job (the playground re-sends one while it polls)
  reclaims it, up to ``max_attempts``.
- ``GET /v1/cron/sweep`` is the backstop (Vercel Cron): purge expired data, reclaim stale
  leases, and process any job nobody asked about, within a time budget.
"""

from __future__ import annotations

import hmac
import os
import socket
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from sqlalchemy import select

from docai.api.deps import ApiKeyDep, SessionDep, SettingsDep, StorageDep, VisitorDep
from docai.api.routes.documents import _get_job
from docai.core.logging import get_logger
from docai.core.retention import purge_expired
from docai.db.models import Job, JobStatus
from docai.schemas.api import JobOut
from docai.worker.queue import claim_job, requeue_stale
from docai.worker.runner import process_job

router = APIRouter(prefix="/v1", tags=["processing"])
log = get_logger(__name__)
SWEEP_BUDGET_S = 240  # stay well inside a 300 s function limit


def _inline_worker_id() -> str:
    return f"inline:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def _process_one(request: Request, job_id: uuid.UUID) -> bool:
    state = request.app.state
    worker_id = _inline_worker_id()
    async with state.sessionmaker() as session:
        job = await claim_job(session, job_id, worker_id, state.settings.job_lock_timeout_s)
    if job is None:
        return False
    await process_job(
        job, state.sessionmaker, state.storage, state.provider, state.settings, worker_id
    )
    return True


@router.post(
    "/jobs/{job_id}/process",
    response_model=JobOut,
    summary="Process a queued job now (serverless mode)",
    description=(
        "Claims the job and runs the pipeline inside this request. Idempotent: if the job is "
        "finished or another request holds a live lease, it returns the current state at once."
    ),
)
async def process_now(
    job_id: uuid.UUID,
    request: Request,
    api_key: ApiKeyDep,
    session: SessionDep,
    settings: SettingsDep,
    visitor: VisitorDep,
) -> JobOut:
    if settings.processing_mode != "inline":
        raise HTTPException(status.HTTP_409_CONFLICT, "this deployment uses a background worker")
    demo, key_id = api_key.kind == "demo", api_key.id
    await _get_job(session, key_id, job_id, visitor_id=visitor, demo=demo)  # ownership
    await session.rollback()  # don't hold a transaction open during the LLM calls
    await _process_one(request, job_id)
    job = await _get_job(session, key_id, job_id, visitor_id=visitor, demo=demo, fresh=True)
    return JobOut.from_job(job)


@router.get("/cron/sweep", include_in_schema=False)
async def cron_sweep(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    storage: StorageDep,
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    secret = settings.cron_secret
    if not secret:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not authorization or not hmac.compare_digest(
        authorization.encode(), f"Bearer {secret}".encode()
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED)
    started = time.monotonic()
    purged = 0
    while time.monotonic() - started < SWEEP_BUDGET_S / 4:
        n = await purge_expired(session, storage, settings.retention_hours)
        purged += n
        if n == 0:
            break
    reclaimed = await requeue_stale(session, settings.job_lock_timeout_s)
    processed = 0
    if settings.processing_mode == "inline":
        ids = (
            (
                await session.execute(
                    select(Job.id)
                    .where(Job.status == JobStatus.queued)
                    .order_by(Job.run_after)
                    .limit(50)
                )
            )
            .scalars()
            .all()
        )
        await session.rollback()
        for job_id in ids:
            if time.monotonic() - started > SWEEP_BUDGET_S / 2:
                break  # leave headroom: one more job could take ~2 min
            processed += int(await _process_one(request, job_id))
    log.info("cron.sweep", purged=purged, reclaimed=reclaimed, processed=processed)
    return {"purged": purged, "reclaimed": reclaimed, "processed": processed}
