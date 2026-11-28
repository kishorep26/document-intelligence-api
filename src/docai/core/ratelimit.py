"""Per-API-key fixed-window rate limiting stored in Postgres (works across replicas)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from docai.db.models import RateLimitCounter

WINDOW = timedelta(minutes=1)


@dataclass
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_at: datetime

    @property
    def retry_after_s(self) -> int:
        return max(1, int((self.reset_at - datetime.now(UTC)).total_seconds()) + 1)


async def hit(session: AsyncSession, api_key_id: uuid.UUID, limit: int) -> RateLimitResult:
    now = datetime.now(UTC)
    window = now.replace(second=0, microsecond=0)
    stmt = (
        insert(RateLimitCounter)
        .values(api_key_id=api_key_id, window_start=window, count=1)
        .on_conflict_do_update(
            index_elements=["api_key_id", "window_start"],
            set_={"count": RateLimitCounter.count + 1},
        )
        .returning(RateLimitCounter.count)
    )
    count = int((await session.execute(stmt)).scalar_one())
    if count == 1:  # first hit in a new window: opportunistically prune old windows
        await session.execute(
            delete(RateLimitCounter).where(
                RateLimitCounter.api_key_id == api_key_id,
                RateLimitCounter.window_start < window - WINDOW,
            )
        )
    await session.commit()
    return RateLimitResult(count <= limit, limit, max(0, limit - count), window + WINDOW)
