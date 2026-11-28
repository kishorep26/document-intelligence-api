"""Outbox-style webhook delivery: lease, deliver concurrently, record, back off.

Delivery rows are written in the same transaction as the job state change (transactional
outbox), so an event is never emitted for a state that was rolled back. A delivery is
retried with exponential backoff plus jitter for up to ``max_attempts`` tries (about a day
with the defaults); after that it is marked ``failed`` and can be re-sent with
``POST /v1/webhooks/{id}/redeliver``.

No database transaction or row lock is held while HTTP requests are in flight: due rows are
*leased* (``next_attempt_at`` pushed into the future) and committed, then delivered in
parallel, then each result is recorded in its own short transaction.
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.core.logging import get_logger
from docai.db.models import ApiKey, DeliveryStatus, Job, WebhookDelivery
from docai.webhooks.signing import HEADER, sign
from docai.webhooks.urls import UnsafeWebhookURL, resolve_public

log = get_logger(__name__)

LEASE = timedelta(seconds=120)
BASE_DELAY_S = 30
MAX_DELAY_S = 6 * 3600


def event_payload(event: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": event,
        "created_at": datetime.now(UTC).isoformat(),
        "data": data,
    }


def job_event_data(job: Job) -> dict[str, Any]:
    return {
        "job_id": str(job.id),
        "document_id": str(job.document_id),
        "status": job.status.value,
        "doc_type": job.doc_type,
        "confidence": job.confidence,
    }


def enqueue_event(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    api_key_id: uuid.UUID,
    url: str | None,
    event: str,
    data: dict[str, Any],
) -> WebhookDelivery | None:
    """Add a delivery row in the caller's transaction (transactional outbox)."""
    if not url:
        return None
    row = WebhookDelivery(
        job_id=job_id,
        api_key_id=api_key_id,
        url=url,
        event=event,
        payload=event_payload(event, data),
    )
    session.add(row)
    return row


def enqueue(session: AsyncSession, job: Job, event: str) -> WebhookDelivery | None:
    return enqueue_event(
        session,
        job_id=job.id,
        api_key_id=job.api_key_id,
        url=job.webhook_url,
        event=event,
        data=job_event_data(job),
    )


def backoff(attempt: int, rng: random.Random | None = None) -> timedelta:
    """30s, 60s, 2m, 4m ... capped at 6h, with +/-20% jitter to avoid thundering herds."""
    base = min(BASE_DELAY_S * 2 ** (attempt - 1), MAX_DELAY_S)
    jitter = (rng or random).uniform(0.8, 1.2)
    return timedelta(seconds=base * jitter)


@dataclass
class _Leased:
    id: uuid.UUID
    job_id: uuid.UUID
    url: str
    event: str
    payload: dict[str, Any]
    secret: str
    attempts: int


@dataclass
class _Outcome:
    ok: bool
    status_code: int | None
    error: str | None
    permanent: bool = False


async def _lease(
    sessionmaker: async_sessionmaker[AsyncSession], limit: int, max_attempts: int
) -> list[_Leased]:
    now = datetime.now(UTC)
    async with sessionmaker() as session:
        rows = (
            await session.execute(
                select(WebhookDelivery, ApiKey.webhook_secret)
                .join(ApiKey, ApiKey.id == WebhookDelivery.api_key_id)
                .where(
                    WebhookDelivery.status == DeliveryStatus.pending,
                    WebhookDelivery.next_attempt_at <= now,
                )
                .order_by(WebhookDelivery.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True, of=WebhookDelivery)
            )
        ).all()
        leased = []
        for row, secret in rows:
            if row.attempts >= max_attempts:  # e.g. a worker died mid-send on the last try
                row.status = DeliveryStatus.failed
                row.last_error = row.last_error or "gave up: attempts exhausted"
                continue
            row.attempts += 1
            row.next_attempt_at = now + LEASE  # if this worker dies, the row becomes due again
            leased.append(
                _Leased(row.id, row.job_id, row.url, row.event, row.payload, secret, row.attempts)
            )
        await session.commit()
    return leased


async def _send(client: httpx.AsyncClient, d: _Leased, allow_private: bool) -> _Outcome:
    try:
        return await _send_unchecked(client, d, allow_private)
    except Exception as exc:  # one bad row must never poison the rest of the batch
        log.exception("webhook.send_crash", delivery_id=str(d.id))
        return _Outcome(False, None, f"internal error: {type(exc).__name__}", permanent=True)


async def _send_unchecked(client: httpx.AsyncClient, d: _Leased, allow_private: bool) -> _Outcome:
    body = json.dumps(d.payload, separators=(",", ":"), sort_keys=True).encode()
    try:
        target = await resolve_public(d.url, allow_private)
    except UnsafeWebhookURL as exc:
        return _Outcome(False, None, str(exc), permanent=True)
    headers = {
        "Host": target.host_header,
        "Content-Type": "application/json",
        "User-Agent": "docai-webhooks/1",
        HEADER: sign(d.secret, body),
        "DocAI-Event": d.event,
        "DocAI-Delivery-Id": str(d.id),
    }
    extensions = {"sni_hostname": target.sni_hostname} if target.sni_hostname else None
    try:
        resp = await client.post(
            target.connect_url, content=body, headers=headers, extensions=extensions
        )
    except (httpx.HTTPError, OSError) as exc:
        return _Outcome(False, None, f"{type(exc).__name__}: {exc}")
    ok = 200 <= resp.status_code < 300
    return _Outcome(ok, resp.status_code, None if ok else f"HTTP {resp.status_code}")


async def deliver_due(
    sessionmaker: async_sessionmaker[AsyncSession],
    client: httpx.AsyncClient,
    *,
    max_attempts: int,
    allow_private: bool,
    limit: int = 20,
) -> int:
    """Lease due deliveries, send them concurrently, record outcomes. Returns the count sent."""
    leased = await _lease(sessionmaker, limit, max_attempts)
    if not leased:
        return 0
    outcomes = await asyncio.gather(*(_send(client, d, allow_private) for d in leased))
    now = datetime.now(UTC)
    async with sessionmaker() as session:
        for d, out in zip(leased, outcomes, strict=True):
            if out.ok:
                status, next_at = DeliveryStatus.delivered, now
            elif out.permanent or d.attempts >= max_attempts:
                status, next_at = DeliveryStatus.failed, now
            else:
                status, next_at = DeliveryStatus.pending, now + backoff(d.attempts)
            await session.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.id == d.id, WebhookDelivery.attempts == d.attempts)
                .values(
                    status=status,
                    next_attempt_at=next_at,
                    last_status_code=out.status_code,
                    last_error=out.error,
                )
            )
            log.info(
                "webhook.attempt",
                delivery_id=str(d.id),
                job_id=str(d.job_id),
                webhook_event=d.event,
                attempt=d.attempts,
                status=status.value,
                http_status=out.status_code,
                error=out.error,
            )
        await session.commit()
    return len(leased)
