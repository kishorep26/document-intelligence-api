"""Outbox-style webhook delivery with retries and exponential backoff."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from docai.core.logging import get_logger
from docai.db.models import ApiKey, DeliveryStatus, Job, WebhookDelivery
from docai.webhooks.signing import HEADER, sign
from docai.webhooks.urls import UnsafeWebhookURL, check_resolved

log = get_logger(__name__)


def job_event_payload(event: str, job: Job) -> dict[str, Any]:
    return {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": event,
        "created_at": datetime.now(UTC).isoformat(),
        "data": {
            "job_id": str(job.id),
            "document_id": str(job.document_id),
            "status": job.status.value,
            "doc_type": job.doc_type,
            "confidence": job.confidence,
        },
    }


def enqueue(session: AsyncSession, job: Job, event: str) -> WebhookDelivery | None:
    """Add a delivery row in the caller's transaction (transactional outbox)."""
    if not job.webhook_url:
        return None
    delivery = WebhookDelivery(
        job_id=job.id,
        api_key_id=job.api_key_id,
        url=job.webhook_url,
        event=event,
        payload=job_event_payload(event, job),
    )
    session.add(delivery)
    return delivery


def backoff(attempt: int) -> timedelta:
    return timedelta(seconds=min(10 * 2 ** (attempt - 1), 3600))


async def deliver_due(
    session: AsyncSession,
    client: httpx.AsyncClient,
    *,
    max_attempts: int,
    allow_private: bool,
    limit: int = 10,
) -> int:
    """Attempt every due delivery once. Returns the number attempted."""
    now = datetime.now(UTC)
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
    for delivery, secret in rows:
        delivery.attempts += 1
        body = json.dumps(delivery.payload, separators=(",", ":"), sort_keys=True).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "docai-webhooks/1",
            HEADER: sign(secret, body),
            "DocAI-Event": delivery.event,
            "DocAI-Delivery-Id": str(delivery.id),
        }
        try:
            await check_resolved(delivery.url, allow_private)
            resp = await client.post(delivery.url, content=body, headers=headers)
            delivery.last_status_code = resp.status_code
            ok = 200 <= resp.status_code < 300
            delivery.last_error = None if ok else f"HTTP {resp.status_code}"
        except UnsafeWebhookURL as exc:
            ok, delivery.last_error = False, str(exc)
            delivery.attempts = max_attempts  # never retry an unsafe target
        except (httpx.HTTPError, OSError) as exc:
            ok, delivery.last_error = False, f"{type(exc).__name__}: {exc}"
        if ok:
            delivery.status = DeliveryStatus.delivered
        elif delivery.attempts >= max_attempts:
            delivery.status = DeliveryStatus.failed
        else:
            delivery.next_attempt_at = now + backoff(delivery.attempts)
        log.info(
            "webhook.attempt",
            delivery_id=str(delivery.id),
            job_id=str(delivery.job_id),
            webhook_event=delivery.event,
            attempt=delivery.attempts,
            status=delivery.status.value,
            http_status=delivery.last_status_code,
        )
    await session.commit()
    return len(rows)
