"""PII retention: delete documents (and, by FK cascade, their jobs, reviews and webhook
deliveries) plus the stored files once they are older than ``retention_hours``.

Runs opportunistically (at most every few minutes per process, from request handlers) and
from the daily cron sweep. Synthetic sample documents are exempt: they back the result
cache and contain no personal data.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.logging import get_logger
from docai.db.models import Document
from docai.storage import ObjectStorage

log = get_logger(__name__)
_last_run = 0.0
MIN_INTERVAL_S = 300


async def purge_expired(
    session: AsyncSession, storage: ObjectStorage, retention_hours: float, batch: int = 200
) -> int:
    """Delete one batch of expired documents. Returns how many were deleted."""
    if retention_hours <= 0:
        return 0
    cutoff = datetime.now(UTC) - timedelta(hours=retention_hours)
    rows = (
        await session.execute(
            select(Document.id, Document.storage_key)
            .where(Document.created_at < cutoff, Document.is_sample.is_(False))
            .limit(batch)
        )
    ).all()
    if not rows:
        return 0
    for _, key in rows:
        try:
            await storage.delete(key)
        except Exception:  # the DB row is still removed; an orphaned blob is not personal data
            log.exception("retention.blob_delete_failed", storage_key=key)
    await session.execute(delete(Document).where(Document.id.in_([r[0] for r in rows])))
    await session.commit()
    log.info("retention.purged", documents=len(rows))
    return len(rows)


async def maybe_purge(
    sessionmaker: async_sessionmaker[AsyncSession], storage: ObjectStorage, retention_hours: float
) -> None:
    """Throttled purge for request paths; never raises."""
    global _last_run
    if retention_hours <= 0 or time.monotonic() - _last_run < MIN_INTERVAL_S:
        return
    _last_run = time.monotonic()
    try:
        async with sessionmaker() as session:
            await purge_expired(session, storage, retention_hours)
    except Exception:
        log.exception("retention.purge_failed")
