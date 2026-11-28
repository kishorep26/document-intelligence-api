"""Spend and abuse controls: a global daily LLM budget and per-visitor / per-IP quotas.

The budget counts the recorded cost of every job created today (UTC) plus a reservation for
jobs still in flight, so concurrent submissions can't all slip under the limit. Unknown model
prices are recorded at the worst-case rate (see ``docai.llm.pricing``), so the budget errs on
the side of stopping early. The check is not transactional across concurrent requests; with
small per-job costs the overshoot is bounded by (concurrent requests x one job's cost).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from docai.db.models import Job, JobStatus

IN_FLIGHT = (JobStatus.queued, JobStatus.processing)


class BudgetExhausted(Exception):
    pass


class QuotaExceeded(Exception):
    pass


def start_of_day() -> datetime:
    now = datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def hash_ip(ip: str, salt: str) -> str:
    """Store a salted hash, never the raw address."""
    return hashlib.sha256(f"{salt}|{ip.strip()}".encode()).hexdigest()


async def spent_today(session: AsyncSession, in_flight_estimate_usd: float) -> float:
    since = start_of_day()
    spent = (
        await session.execute(
            select(func.coalesce(func.sum(Job.cost_usd), 0.0)).where(Job.created_at >= since)
        )
    ).scalar_one()
    in_flight = (
        await session.execute(
            select(func.count()).where(Job.created_at >= since, Job.status.in_(IN_FLIGHT))
        )
    ).scalar_one()
    return float(spent) + int(in_flight) * in_flight_estimate_usd


async def check_budget(
    session: AsyncSession, daily_budget_usd: float | None, in_flight_estimate_usd: float
) -> None:
    if daily_budget_usd is None:
        return
    if await spent_today(session, in_flight_estimate_usd) >= daily_budget_usd:
        raise BudgetExhausted("today's LLM budget for this service is used up; try tomorrow")


async def check_quotas(
    session: AsyncSession,
    *,
    visitor_id: str | None,
    ip_hash: str | None,
    per_visitor: int,
    per_ip: int,
) -> None:
    """Count today's *paid* submissions (cached sample results are free)."""
    since = start_of_day()
    base = select(func.count()).where(Job.created_at >= since, Job.cached_from.is_(None))
    if visitor_id:
        n = (await session.execute(base.where(Job.visitor_id == visitor_id))).scalar_one()
        if n >= per_visitor:
            raise QuotaExceeded(f"daily limit of {per_visitor} documents per visitor reached")
    if ip_hash:
        n = (await session.execute(base.where(Job.client_ip_hash == ip_hash))).scalar_one()
        if n >= per_ip:
            raise QuotaExceeded(f"daily limit of {per_ip} documents per network reached")
