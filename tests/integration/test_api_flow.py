from __future__ import annotations

import asyncio
import io
from typing import Any

import httpx
import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.cli import ensure_key
from docai.db.models import ApiKey, DeliveryStatus, Job, JobStatus, WebhookDelivery
from docai.webhooks import delivery
from docai.webhooks.signing import verify
from docai.worker.runner import Worker
from tests.integration.conftest import submit, tiny_pdf


async def test_health_and_ready(app_client: httpx.AsyncClient) -> None:
    assert (await app_client.get("/healthz")).json() == {"status": "ok"}
    r = await app_client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["checks"] == {"database": True, "storage": True}


async def test_openapi_lists_core_routes(app_client: httpx.AsyncClient) -> None:
    paths = (await app_client.get("/openapi.json")).json()["paths"]
    for p in ("/v1/documents", "/v1/jobs/{job_id}", "/v1/review", "/v1/preprocess/compress"):
        assert p in paths


async def test_auth_required(app_client: httpx.AsyncClient, api_key: ApiKey) -> None:
    r = await app_client.get("/v1/jobs", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = await app_client.get("/v1/jobs", headers={"X-API-Key": "dai_testkey1_" + "x" * 32})
    assert r.status_code == 200
    assert "X-RateLimit-Remaining" in r.headers


async def test_submit_process_poll_download(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker, dataset: dict[str, Any]
) -> None:
    sample = dataset["invoice_01"]
    r = await submit(app_client, sample.render(), sample.filename)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "queued"
    assert job["document"]["content_type"] == "application/pdf"

    assert await worker.run_once()
    assert not await worker.run_once()  # queue drained

    done = (await app_client.get(f"/v1/jobs/{job['id']}")).json()
    assert done["status"] == "completed"
    assert done["doc_type"] == "invoice"
    assert done["result"]["data"]["invoice_number"] == sample.truth["invoice_number"]
    assert done["validation"] == []
    assert done["confidence"] >= 0.8
    assert done["usage"]["provider"] == "fake"
    assert done["document"]["page_count"] == 1

    original = await app_client.get(f"/v1/jobs/{job['id']}/document")
    assert original.content == sample.render()
    assert original.headers["content-type"] == "application/pdf"

    listing = (await app_client.get("/v1/jobs", params={"status": "completed"})).json()
    assert [j["id"] for j in listing["items"]] == [job["id"]]


async def test_jobs_are_scoped_to_their_api_key(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    job = (await submit(app_client, dataset["receipt_01"].render(), "r.pdf")).json()
    other = "dai_otherkey_" + "y" * 32
    async with sessionmaker() as session:
        await ensure_key(session, other, "other")
    r = await app_client.get(f"/v1/jobs/{job['id']}", headers={"Authorization": f"Bearer {other}"})
    assert r.status_code == 404


async def test_pagination(app_client: httpx.AsyncClient, api_key: ApiKey) -> None:
    ids = [(await submit(app_client, tiny_pdf(i), f"{i}.pdf")).json()["id"] for i in range(5)]
    page1 = (await app_client.get("/v1/jobs", params={"limit": 2})).json()
    page2 = (
        await app_client.get("/v1/jobs", params={"limit": 2, "cursor": page1["next_cursor"]})
    ).json()
    page3 = (
        await app_client.get("/v1/jobs", params={"limit": 2, "cursor": page2["next_cursor"]})
    ).json()
    got = [j["id"] for p in (page1, page2, page3) for j in p["items"]]
    assert got == list(reversed(ids))
    assert page3["next_cursor"] is None


async def test_idempotency(
    app_client: httpx.AsyncClient, api_key: ApiKey, dataset: dict[str, Any]
) -> None:
    data = dataset["receipt_01"].render()
    first = await submit(app_client, data, "r.pdf", idempotency_key="abc-123")
    again = await submit(app_client, data, "r.pdf", idempotency_key="abc-123")
    assert first.status_code == 202
    assert again.status_code == 200
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    conflict = await submit(app_client, tiny_pdf("other"), "x.pdf", idempotency_key="abc-123")
    assert conflict.status_code == 409


async def test_input_validation(
    app_client: httpx.AsyncClient, api_key: ApiKey, settings: Any
) -> None:
    r = await submit(app_client, b"hello world", "a.txt")
    assert r.status_code == 415
    r = await submit(app_client, b"%PDF-1.4", "a.pdf", doc_type="passport")
    assert r.status_code == 422
    r = await submit(app_client, b"%PDF-1.4", "a.pdf", webhook_url="ftp://x")
    assert r.status_code == 422
    big = b"%PDF-1.4" + b"0" * (settings.max_upload_mb * 2**20 + 1)
    r = await submit(app_client, big, "big.pdf")
    assert r.status_code == 413


async def test_rate_limit(
    app_client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    key = "dai_ratelim1_" + "z" * 32
    async with sessionmaker() as session:
        row = await ensure_key(session, key, "limited")
        row.rate_limit_per_minute = 2
        await session.commit()
    h = {"Authorization": f"Bearer {key}"}
    codes = [(await app_client.get("/v1/jobs", headers=h)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = await app_client.get("/v1/jobs", headers=h)
    assert int(r.headers["Retry-After"]) >= 1


async def test_review_queue_correct_flow(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker, dataset: dict[str, Any]
) -> None:
    sample = dataset["invoice_05"]  # printed total doesn't add up
    job = (await submit(app_client, sample.render(), sample.filename)).json()
    await worker.run_once()
    queued = (await app_client.get("/v1/review")).json()["items"]
    assert [j["id"] for j in queued] == [job["id"]]
    assert queued[0]["status"] == "needs_review"
    assert "totals_add_up" in {i["rule"] for i in queued[0]["validation"]}

    fixed = {**queued[0]["result"]["data"], "total": round(sample.truth["total"] - 100, 2)}
    bad = await app_client.post(
        f"/v1/review/{job['id']}",
        json={"decision": "correct", "reviewer": "qa@example.com", "corrected_data": {"x": 1}},
    )
    assert bad.status_code == 422
    r = await app_client.post(
        f"/v1/review/{job['id']}",
        json={"decision": "correct", "reviewer": "qa@example.com", "corrected_data": fixed},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed"
    assert body["validation"] == []
    assert body["result"]["data"]["total"] == fixed["total"]
    assert body["reviews"][0]["decision"] == "correct"
    assert (await app_client.get("/v1/review")).json()["items"] == []
    again = await app_client.post(
        f"/v1/review/{job['id']}", json={"decision": "approve", "reviewer": "qa"}
    )
    assert again.status_code == 409


@pytest.mark.parametrize(("decision", "final"), [("approve", "completed"), ("reject", "failed")])
async def test_review_approve_or_reject(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    dataset: dict[str, Any],
    decision: str,
    final: str,
) -> None:
    job = (await submit(app_client, dataset["receipt_02"].render(), "r.png")).json()
    await worker.run_once()
    r = await app_client.post(
        f"/v1/review/{job['id']}", json={"decision": decision, "reviewer": "qa", "comment": "ok"}
    )
    assert r.json()["status"] == final


async def test_signed_webhook_delivery_and_retry(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    hook = "http://127.0.0.1:9/docai"
    job = (
        await submit(app_client, dataset["invoice_01"].render(), "i.pdf", webhook_url=hook)
    ).json()
    await worker.run_once()

    received: list[httpx.Request] = []
    responses = iter([httpx.Response(500), httpx.Response(204)])

    def handler(req: httpx.Request) -> httpx.Response:
        received.append(req)
        return next(responses)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await delivery.deliver_due(sessionmaker, client, max_attempts=5, allow_private=True)
        async with sessionmaker() as s:
            row = (await s.execute(select(WebhookDelivery))).scalar_one()
            assert row.status == DeliveryStatus.pending and row.attempts == 1
            assert row.next_attempt_at > row.created_at  # backed off
            row.next_attempt_at = row.created_at  # make it due now
            await s.commit()
        await delivery.deliver_due(sessionmaker, client, max_attempts=5, allow_private=True)

    async with sessionmaker() as s:
        row = (await s.execute(select(WebhookDelivery))).scalar_one()
        assert row.status == DeliveryStatus.delivered and row.attempts == 2
    req = received[-1]
    assert req.headers["DocAI-Event"] == "job.completed"
    assert verify(api_key.webhook_secret, req.content, req.headers["DocAI-Signature"])
    assert f'"job_id":"{job["id"]}"' in req.content.decode()


async def test_preprocess_endpoints(app_client: httpx.AsyncClient, api_key: ApiKey) -> None:
    buf = io.BytesIO()
    Image.effect_noise((900, 600), 60).convert("RGB").save(buf, format="PNG")
    img = buf.getvalue()
    r = await app_client.post(
        "/v1/preprocess/resize",
        files={"file": ("a.png", img)},
        data={"width": "300", "mode": "fit", "format": "png"},
    )
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).size == (300, 200)
    r = await app_client.post(
        "/v1/preprocess/compress", files={"file": ("a.png", img)}, data={"target_kb": "40"}
    )
    assert r.status_code == 200
    assert len(r.content) <= 40 * 1024 and r.headers["X-Target-Met"] == "true"
    r = await app_client.post("/v1/preprocess/normalize", files={"file": ("a.png", img)})
    assert r.status_code == 200
    r = await app_client.post(
        "/v1/preprocess/resize", files={"file": ("a.pdf", b"%PDF-1.4")}, data={"width": "10"}
    )
    assert r.status_code == 415


async def test_schema_endpoints(app_client: httpx.AsyncClient) -> None:
    types = (await app_client.get("/v1/schemas")).json()["doc_types"]
    assert {t["doc_type"] for t in types} >= {"invoice", "receipt", "id_card"}
    schema = (await app_client.get("/v1/schemas/invoice")).json()
    assert "line_items" in schema["properties"]


async def test_job_status_counts(
    sessionmaker: async_sessionmaker[AsyncSession],
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    dataset: dict[str, Any],
) -> None:
    for sid in ("invoice_01", "invoice_05", "receipt_03"):
        await submit(app_client, dataset[sid].render(), dataset[sid].filename)
    while await worker.run_once():
        pass
    async with sessionmaker() as s:
        statuses = sorted(j.status.value for j in (await s.execute(select(Job))).scalars())
    assert statuses == [JobStatus.completed, JobStatus.needs_review, JobStatus.needs_review]


async def test_webhook_http_calls_hold_no_row_locks_and_redeliver(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    job = (
        await submit(
            app_client, dataset["invoice_01"].render(), "i.pdf", webhook_url="http://127.0.0.1:9/h"
        )
    ).json()
    await worker.run_once()
    lock_free: list[bool] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        # While the request is in flight another transaction can lock the row immediately.
        async with sessionmaker() as s:
            rows = await s.execute(select(WebhookDelivery).with_for_update(nowait=True))
            lock_free.append(rows.scalar_one().attempts == 1)
            await s.rollback()
        return httpx.Response(410)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await delivery.deliver_due(sessionmaker, client, max_attempts=1, allow_private=True)
    assert lock_free == [True]

    hooks = (await app_client.get(f"/v1/jobs/{job['id']}/webhooks")).json()
    assert [(h["event"], h["status"], h["last_status_code"]) for h in hooks] == [
        ("job.completed", "failed", 410)
    ]
    r = await app_client.post(f"/v1/webhooks/{hooks[0]['id']}/redeliver")
    assert r.status_code == 200
    assert r.json()["status"] == "pending" and r.json()["attempts"] == 0


async def test_concurrent_reviews_are_serialised(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker, dataset: dict[str, Any]
) -> None:
    job = (await submit(app_client, dataset["receipt_02"].render(), "r.png")).json()
    await worker.run_once()
    url = f"/v1/review/{job['id']}"
    results = await asyncio.gather(
        app_client.post(url, json={"decision": "approve", "reviewer": "a"}),
        app_client.post(url, json={"decision": "reject", "reviewer": "b"}),
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    final = (await app_client.get(f"/v1/jobs/{job['id']}")).json()
    assert len(final["reviews"]) == 1


async def test_review_input_validation_and_consistency(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker, dataset: dict[str, Any]
) -> None:
    sample = dataset["invoice_05"]
    job = (await submit(app_client, sample.render(), sample.filename)).json()
    await worker.run_once()
    url = f"/v1/review/{job['id']}"
    data = (await app_client.get(f"/v1/jobs/{job['id']}")).json()["result"]["data"]

    bad_type = await app_client.post(
        url, json={"decision": "correct", "reviewer": "r", "corrected_data": data, "doc_type": "x"}
    )
    assert bad_type.status_code == 422  # was a 500

    still_wrong = await app_client.post(
        url, json={"decision": "correct", "reviewer": "r", "corrected_data": data}
    )
    assert still_wrong.status_code == 422  # correction still fails totals_add_up
    assert "totals_add_up" in still_wrong.text

    fixed = {**data, "total": round(sample.truth["total"] - 100, 2)}
    ok = (
        await app_client.post(
            url, json={"decision": "correct", "reviewer": "r", "corrected_data": fixed}
        )
    ).json()
    assert ok["status"] == "completed"
    assert ok["confidence"] == ok["result"]["confidence"]["score"] == 1.0


async def test_naive_cursor_is_a_400(app_client: httpx.AsyncClient, api_key: ApiKey) -> None:
    import base64
    import uuid

    naive = base64.urlsafe_b64encode(f"2026-01-01T00:00:00|{uuid.uuid4()}".encode()).decode()
    r = await app_client.get("/v1/jobs", params={"cursor": naive})
    assert r.status_code == 400  # was a 500
    assert (await app_client.get("/v1/review", params={"cursor": "%%%"})).status_code == 400


async def test_review_queue_pagination(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker
) -> None:
    for i in range(5):
        await submit(app_client, tiny_pdf(i), f"{i}.pdf")  # no keywords: low-confidence forms
    while await worker.run_once():
        pass
    seen: list[str] = []
    cursor = None
    for _ in range(4):
        params: dict[str, Any] = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        page = (await app_client.get("/v1/review", params=params)).json()
        seen += [j["id"] for j in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 5


async def test_one_bad_webhook_does_not_poison_the_batch(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    for i in range(2):
        await submit(app_client, tiny_pdf(i), f"{i}.pdf", webhook_url=f"http://127.0.0.1:9/ok{i}")
    while await worker.run_once():
        pass
    async with sessionmaker() as s:  # a row that slipped past validation (legacy data)
        first = (await s.execute(select(WebhookDelivery).limit(1))).scalar_one()
        first.url = "https://example.com:99999/x"
        await s.commit()
        bad_id = first.id

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(204))
    ) as client:
        await delivery.deliver_due(sessionmaker, client, max_attempts=3, allow_private=True)
    async with sessionmaker() as s:
        rows = {r.id: r for r in (await s.execute(select(WebhookDelivery))).scalars()}
    assert rows[bad_id].status == DeliveryStatus.failed
    others = [r for rid, r in rows.items() if rid != bad_id]
    assert others and all(r.status == DeliveryStatus.delivered for r in others)


async def test_lease_never_resends_exhausted_rows(
    app_client: httpx.AsyncClient,
    api_key: ApiKey,
    worker: Worker,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await submit(app_client, tiny_pdf(), "x.pdf", webhook_url="http://127.0.0.1:9/h")
    await worker.run_once()
    async with sessionmaker() as s:  # a worker died after leasing the final attempt
        row = (await s.execute(select(WebhookDelivery))).scalar_one()
        row.attempts = 3
        await s.commit()
    sent: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(204))
    ) as client:
        await delivery.deliver_due(sessionmaker, client, max_attempts=3, allow_private=True)
    assert sent == []
    async with sessionmaker() as s:
        assert (await s.execute(select(WebhookDelivery))).scalar_one().status == "failed"


async def test_malformed_webhook_url_is_422_not_500(
    app_client: httpx.AsyncClient, api_key: ApiKey
) -> None:
    for url in ("https://[::1/x", "https://example.com:99999/x"):
        r = await submit(app_client, tiny_pdf(), "x.pdf", webhook_url=url)
        assert r.status_code == 422, url


async def test_review_with_absurd_numbers_is_422(
    app_client: httpx.AsyncClient, api_key: ApiKey, worker: Worker, dataset: dict[str, Any]
) -> None:
    sample = dataset["invoice_05"]
    job = (await submit(app_client, sample.render(), sample.filename)).json()
    await worker.run_once()
    data = (await app_client.get(f"/v1/jobs/{job['id']}")).json()["result"]["data"]
    r = await app_client.post(
        f"/v1/review/{job['id']}",
        json={
            "decision": "correct",
            "reviewer": "r",
            "corrected_data": {**data, "total": 1e30, "subtotal": 1e30},
        },
    )
    assert r.status_code == 422 and "number_out_of_range" in r.text
