"""Serverless (inline-processing) mode, the restricted demo key, spend controls, retention."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docai.api.app import create_app
from docai.core.config import Settings
from docai.db.models import Document, Job, JobStatus, Review, WebhookDelivery
from docai.llm.base import ClassifyResult, ExtractResult, RateLimitedError
from docai.llm.fake import FakeProvider
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import DocType
from docai.storage import LocalStorage
from tests.integration.conftest import API_KEY, tiny_pdf

DEMO_KEY = "dai_demokey1_" + "d" * 32


class PricedFake(FakeProvider):
    """Fake provider that reports a cost, so budget accounting can be tested."""

    calls = 0

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        PricedFake.calls += 1
        out = await super().classify(doc)
        out.usage.cost_usd = 0.01
        return out

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        PricedFake.calls += 1
        out = await super().extract(doc, doc_type)
        out.usage.cost_usd = 0.02
        return out


@pytest.fixture
def inline_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "processing_mode": "inline",
            "demo_api_key": DEMO_KEY,
            "bootstrap_api_key": API_KEY,
            "demo_docs_per_visitor_per_day": 3,
            "demo_docs_per_ip_per_day": 4,
            "retention_hours": 6,
            "cron_secret": "cron-s3cret",
            "job_lock_timeout_s": 60,
        }
    )


async def _client(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], **overrides: Any
) -> AsyncIterator[httpx.AsyncClient]:
    settings = settings.model_copy(update=overrides)
    PricedFake.calls = 0
    app = create_app(
        settings, storage=LocalStorage(settings.storage_local_dir), provider=PricedFake()
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        client.app = app  # type: ignore[attr-defined]
        yield client


@pytest.fixture
async def demo(
    inline_settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> AsyncIterator[httpx.AsyncClient]:
    async for c in _client(inline_settings, sessionmaker):
        yield c


def as_visitor(visitor: str, ip: str = "203.0.113.7") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {DEMO_KEY}",
        "X-DocAI-Visitor": visitor,
        "X-DocAI-Client-IP": ip,
    }


async def upload(
    c: httpx.AsyncClient, data: bytes, headers: dict[str, str], **form: str
) -> httpx.Response:
    return await c.post(
        "/v1/documents", files={"file": ("doc.pdf", data)}, data=form, headers=headers
    )


async def test_inline_processing_end_to_end(
    demo: httpx.AsyncClient, dataset: dict[str, Any], sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    v = as_visitor("alice")
    job = (await upload(demo, dataset["invoice_01"].render(), v)).json()
    assert job["status"] == "queued"
    done = await demo.post(f"/v1/jobs/{job['id']}/process", headers=v)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "completed"
    again = await demo.post(f"/v1/jobs/{job['id']}/process", headers=v)
    assert again.json()["status"] == "completed"  # idempotent, no second run
    assert PricedFake.calls == 2
    async with sessionmaker() as s:
        assert (await s.get(Job, job["id"])).cost_usd == pytest.approx(0.03)  # type: ignore[union-attr]


async def test_expired_inline_lease_is_reclaimed(
    demo: httpx.AsyncClient, dataset: dict[str, Any], sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    v = as_visitor("bob")
    job = (await upload(demo, dataset["invoice_01"].render(), v)).json()
    async with sessionmaker() as s:  # a function instance claimed it and was killed
        await s.execute(
            update(Job).values(
                status=JobStatus.processing,
                attempts=1,
                locked_by="inline:dead",
                locked_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        await s.commit()
    r = await demo.post(f"/v1/jobs/{job['id']}/process", headers=v)
    assert r.json()["status"] == "completed" and r.json()["attempts"] == 2


async def test_live_inline_lease_is_not_stolen(
    demo: httpx.AsyncClient, dataset: dict[str, Any], sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    v = as_visitor("bob")
    job = (await upload(demo, dataset["invoice_01"].render(), v)).json()
    async with sessionmaker() as s:
        await s.execute(
            update(Job).values(
                status=JobStatus.processing,
                attempts=1,
                locked_by="inline:alive",
                locked_at=datetime.now(UTC),
            )
        )
        await s.commit()
    r = await demo.post(f"/v1/jobs/{job['id']}/process", headers=v)
    assert r.json()["status"] == "processing" and PricedFake.calls == 0


async def test_demo_key_restrictions(demo: httpx.AsyncClient, dataset: dict[str, Any]) -> None:
    v = as_visitor("carol")
    for method, path in (
        ("GET", "/v1/jobs"),
        ("GET", "/v1/review"),
        ("POST", "/v1/review/00000000-0000-0000-0000-000000000000"),
        ("GET", "/v1/jobs/00000000-0000-0000-0000-000000000000/webhooks"),
    ):
        r = await demo.request(
            method, path, headers=v, json={"decision": "approve", "reviewer": "x"}
        )
        assert r.status_code == 403, path
    r = await demo.post("/v1/preprocess/normalize", files={"file": ("a.pdf", b"%PDF")}, headers=v)
    assert r.status_code == 403
    pdf = dataset["invoice_01"].render()
    r = await upload(demo, pdf, v, webhook_url="https://example.com/h")
    assert r.status_code == 403
    no_visitor = {"Authorization": f"Bearer {DEMO_KEY}"}
    assert (await upload(demo, pdf, no_visitor)).status_code == 400


async def test_visitors_cannot_see_each_other(
    demo: httpx.AsyncClient, dataset: dict[str, Any]
) -> None:
    job = (await upload(demo, dataset["invoice_01"].render(), as_visitor("dave"))).json()
    eve = as_visitor("eve")
    for method, path in (
        ("GET", f"/v1/jobs/{job['id']}"),
        ("GET", f"/v1/jobs/{job['id']}/document"),
        ("POST", f"/v1/jobs/{job['id']}/process"),
        ("DELETE", f"/v1/jobs/{job['id']}"),
    ):
        assert (await demo.request(method, path, headers=eve)).status_code == 404, path
    assert (await demo.get(f"/v1/jobs/{job['id']}", headers=as_visitor("dave"))).status_code == 200


async def test_per_visitor_and_per_ip_quotas(demo: httpx.AsyncClient) -> None:
    codes = [
        (await upload(demo, tiny_pdf(i), as_visitor("frank", ip="198.51.100.1"))).status_code
        for i in range(4)
    ]
    assert codes == [202, 202, 202, 429]
    # Same network, new visitor id (cleared cookies): the per-IP limit (4) still applies.
    codes = [
        (await upload(demo, tiny_pdf(10 + i), as_visitor("frank2", ip="198.51.100.1"))).status_code
        for i in range(2)
    ]
    assert codes == [202, 429]


async def test_budget_blocks_submission_and_processing(
    inline_settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    async for c in _client(inline_settings, sessionmaker, daily_budget_usd=0.05):
        v = as_visitor("gina")
        first = (await upload(c, dataset["invoice_01"].render(), v)).json()
        await c.post(f"/v1/jobs/{first['id']}/process", headers=v)  # costs 0.03
        second = (await upload(c, dataset["invoice_02"].render(), v)).json()  # 0.03 + 0.05 reserved
        third = await upload(c, dataset["receipt_01"].render(), v)
        assert third.status_code == 503 and int(third.headers["Retry-After"]) > 0
        r = await c.post(f"/v1/jobs/{second['id']}/process", headers=v)
        assert r.json()["status"] == "failed" and "budget" in r.json()["error"]


async def test_unknown_cost_counts_at_worst_case_for_budget(
    inline_settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    async with sessionmaker() as s:
        from docai.cli import ensure_key

        key = await ensure_key(s, API_KEY, "bootstrap")
        doc = Document(
            api_key_id=key.id,
            filename="x",
            content_type="application/pdf",
            size_bytes=1,
            sha256="0" * 64,
            storage_key="k",
        )
        s.add_all(
            [
                doc,
                Job(
                    api_key_id=key.id,
                    document=doc,
                    status=JobStatus.completed,
                    cost_usd=0.5,
                    reviews=[],
                ),
            ]
        )
        await s.commit()
    async for c in _client(inline_settings, sessionmaker, daily_budget_usd=0.4):
        r = await upload(c, tiny_pdf(), as_visitor("hal"))
        assert r.status_code == 503


async def test_sample_results_are_cached_and_free(
    demo: httpx.AsyncClient, dataset: dict[str, Any]
) -> None:
    pdf = dataset["receipt_01"].render()
    first_v = {**as_visitor("ivy"), "X-DocAI-Sample": "receipt_01"}
    first = (await upload(demo, pdf, first_v)).json()
    first = (await demo.post(f"/v1/jobs/{first['id']}/process", headers=first_v)).json()
    assert PricedFake.calls == 2 and first["status"] == "completed"
    for i in range(5):  # more than the per-visitor quota: cached results don't count
        v = {**as_visitor(f"jack{i}", ip="192.0.2.9"), "X-DocAI-Sample": "receipt_01"}
        again = await upload(demo, pdf, v)
        assert again.status_code == 202
        body = again.json()
        assert body["cached"] and body["status"] == "completed"
        assert body["id"] != first["id"]
        assert body["result"]["data"] == first["result"]["data"]
        assert body["usage"]["cost_usd"] == 0.0
    assert PricedFake.calls == 2


async def test_retention_purge_and_delete(
    demo: httpx.AsyncClient,
    inline_settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    v = as_visitor("kim")
    old = (await upload(demo, dataset["invoice_05"].render(), v)).json()
    await demo.post(f"/v1/jobs/{old['id']}/process", headers=v)
    sample_v = {**v, "X-DocAI-Sample": "receipt_01"}
    sample = (await upload(demo, dataset["receipt_01"].render(), sample_v)).json()
    async with sessionmaker() as s:
        job = await s.get(Job, old["id"])
        assert job is not None
        s.add(Review(job_id=job.id, decision="approve", reviewer="r"))
        s.add(
            WebhookDelivery(
                job_id=job.id,
                api_key_id=job.api_key_id,
                url="https://e.x/h",
                event="job.completed",
                payload={},
            )
        )
        await s.execute(update(Document).values(created_at=datetime.now(UTC) - timedelta(hours=7)))
        await s.commit()
        old_key = job.document.storage_key
    root = Path(inline_settings.storage_local_dir)
    assert (root / old_key).exists()

    assert (await demo.get("/v1/cron/sweep")).status_code == 401
    r = await demo.get("/v1/cron/sweep", headers={"Authorization": "Bearer cron-s3cret"})
    assert r.status_code == 200 and r.json()["purged"] == 1
    async with sessionmaker() as s:
        assert await s.get(Job, old["id"]) is None
        assert (await s.execute(select(Review))).first() is None
        assert (await s.execute(select(WebhookDelivery))).first() is None
        assert await s.get(Job, sample["id"]) is not None  # samples are exempt
    assert not (root / old_key).exists()

    fresh = (await upload(demo, tiny_pdf(), v)).json()
    assert (await demo.delete(f"/v1/jobs/{fresh['id']}", headers=v)).status_code == 204
    assert (await demo.get(f"/v1/jobs/{fresh['id']}", headers=v)).status_code == 404


async def test_cron_sweep_processes_abandoned_jobs(
    demo: httpx.AsyncClient, dataset: dict[str, Any]
) -> None:
    v = as_visitor("lee")
    job = (await upload(demo, dataset["invoice_01"].render(), v)).json()
    r = await demo.get("/v1/cron/sweep", headers={"Authorization": "Bearer cron-s3cret"})
    assert r.json()["processed"] == 1
    assert (await demo.get(f"/v1/jobs/{job['id']}", headers=v)).json()["status"] == "completed"


async def test_worker_mode_api_has_no_llm_client(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], api_key: Any
) -> None:
    app = create_app(settings.model_copy(update={"llm_provider": "anthropic"}))
    async with app.router.lifespan_context(app):
        assert app.state.provider is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            r = await c.post(
                "/v1/jobs/00000000-0000-0000-0000-000000000000/process",
                headers={"Authorization": f"Bearer {API_KEY}"},
            )
            assert r.status_code == 409


class ThrottledOnce(PricedFake):
    """First classify call is rate limited (HTTP 429), later calls succeed."""

    throttles = 1

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        if ThrottledOnce.throttles > 0:
            ThrottledOnce.throttles -= 1
            raise RateLimitedError("rate limited by the LLM provider", 30.0)
        return await super().classify(doc)


async def _throttled_client(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], throttles: int, **kw: Any
) -> AsyncIterator[httpx.AsyncClient]:
    ThrottledOnce.throttles = throttles
    PricedFake.calls = 0
    s = settings.model_copy(update=kw)
    app = create_app(s, storage=LocalStorage(s.storage_local_dir), provider=ThrottledOnce())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _make_due(sessionmaker: async_sessionmaker[AsyncSession], job_id: str) -> None:
    async with sessionmaker() as s:
        await s.execute(update(Job).where(Job.id == job_id).values(run_after=datetime.now(UTC)))
        await s.commit()


async def test_rate_limited_job_is_deferred_without_using_an_attempt(
    inline_settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    async for c in _throttled_client(inline_settings, sessionmaker, throttles=1):
        v = as_visitor("rita")
        job = (await upload(c, dataset["invoice_01"].render(), v)).json()
        r = (await c.post(f"/v1/jobs/{job['id']}/process", headers=v)).json()
        assert r["status"] == "queued"
        assert r["attempts"] == 0  # the attempt was handed back
        assert "rate limited" in r["error"]
        wait = datetime.fromisoformat(r["next_attempt_at"]) - datetime.now(UTC)
        assert timedelta(seconds=25) < wait <= timedelta(seconds=38)  # 30 s + <=25% jitter

        # Polling before the wait is over does not hit the provider again.
        again = (await c.post(f"/v1/jobs/{job['id']}/process", headers=v)).json()
        assert again["status"] == "queued" and PricedFake.calls == 0

        # The daily budget still reserves the deferred job; the quota counted it once.
        async with sessionmaker() as s:
            from docai.core.spend import spent_today

            assert await spent_today(s, 0.05) == pytest.approx(0.05)
            row = await s.get(Job, job["id"])
            assert row is not None and row.rate_limit_deferrals == 1

        await _make_due(sessionmaker, job["id"])
        done = (await c.post(f"/v1/jobs/{job['id']}/process", headers=v)).json()
        assert done["status"] == "completed" and done["attempts"] == 1
        assert done["next_attempt_at"] is None


async def test_rate_limit_deferrals_are_capped(
    inline_settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    dataset: dict[str, Any],
) -> None:
    async for c in _throttled_client(
        inline_settings, sessionmaker, throttles=10, rate_limit_max_deferrals=1
    ):
        v = as_visitor("sam")
        job = (await upload(c, dataset["invoice_01"].render(), v)).json()
        statuses = []
        for _ in range(4):
            r = (await c.post(f"/v1/jobs/{job['id']}/process", headers=v)).json()
            statuses.append((r["status"], r["attempts"]))
            await _make_due(sessionmaker, job["id"])
        # 1st: deferred for free; then normal transient retries use attempts until max (3).
        assert statuses == [("queued", 0), ("queued", 1), ("queued", 2), ("failed", 3)]
