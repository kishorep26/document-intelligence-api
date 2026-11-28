"""Webhook delivery inspection and manual redelivery."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from docai.api.deps import SessionDep, StandardKeyDep
from docai.db.models import DeliveryStatus, Job, WebhookDelivery

router = APIRouter(prefix="/v1", tags=["webhooks"])


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    event: str
    url: str
    status: DeliveryStatus
    attempts: int
    last_status_code: int | None
    last_error: str | None
    next_attempt_at: datetime
    created_at: datetime


@router.get(
    "/jobs/{job_id}/webhooks",
    response_model=list[DeliveryOut],
    summary="Webhook deliveries for a job",
)
async def list_deliveries(
    job_id: uuid.UUID, api_key: StandardKeyDep, session: SessionDep
) -> list[DeliveryOut]:
    job = await session.get(Job, job_id)
    if job is None or job.api_key_id != api_key.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    rows = (
        await session.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.job_id == job_id)
            .order_by(WebhookDelivery.created_at)
        )
    ).scalars()
    return [DeliveryOut.model_validate(r) for r in rows]


@router.post(
    "/webhooks/{delivery_id}/redeliver",
    response_model=DeliveryOut,
    summary="Queue a delivery to be sent again now (e.g. after it failed permanently)",
)
async def redeliver(
    delivery_id: uuid.UUID, api_key: StandardKeyDep, session: SessionDep
) -> DeliveryOut:
    row = (
        await session.execute(
            select(WebhookDelivery)
            .where(WebhookDelivery.id == delivery_id, WebhookDelivery.api_key_id == api_key.id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "delivery not found")
    row.status = DeliveryStatus.pending
    row.attempts = 0
    row.next_attempt_at = datetime.now(UTC)
    row.last_error = None
    await session.commit()
    return DeliveryOut.model_validate(row)
