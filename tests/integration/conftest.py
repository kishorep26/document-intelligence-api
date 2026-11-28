"""Integration fixtures: a real PostgreSQL database (migrated with Alembic) and the ASGI app.

Set DOCAI_TEST_DATABASE_URL (e.g. postgresql+asyncpg://docai:docai@localhost:5432/docai_test).
The schema is rebuilt from migrations once per session and tables are truncated per test.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from docai.api.app import create_app
from docai.cli import ensure_key
from docai.core.config import Settings
from docai.db.models import ApiKey
from docai.db.session import make_engine, make_sessionmaker
from docai.llm.base import LLMProvider
from docai.llm.fake import FakeProvider
from docai.storage import LocalStorage
from docai.worker.runner import Worker

DB_URL = os.environ.get("DOCAI_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
API_KEY = "dai_testkey1_" + "x" * 32

pytestmark = pytest.mark.integration


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if DB_URL:
        return
    skip = pytest.mark.skip(reason="DOCAI_TEST_DATABASE_URL not set")
    for item in items:
        if "integration" in str(item.path):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def migrated() -> Iterator[str]:
    assert DB_URL
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = DB_URL
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield DB_URL


@pytest.fixture(scope="session")
async def engine(migrated: str) -> AsyncIterator[AsyncEngine]:
    eng = make_engine(migrated)
    yield eng
    await eng.dispose()


@pytest.fixture
async def sessionmaker(engine: AsyncEngine) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE webhook_deliveries, reviews, jobs, documents, rate_limit_counters, "
                "api_keys CASCADE"
            )
        )
    yield make_sessionmaker(engine)


@pytest.fixture
def settings(migrated: str, tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        database_url=migrated,
        storage_local_dir=str(tmp_path / "objects"),
        llm_provider="fake",
        log_json=True,
        log_level="WARNING",
        webhook_allow_private_hosts=True,
        default_rate_limit_per_minute=1000,
        worker_poll_interval_s=0.01,
    )


@pytest.fixture
def provider() -> LLMProvider:
    return FakeProvider()


@pytest.fixture
async def app_client(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    provider: LLMProvider,
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, storage=LocalStorage(settings.storage_local_dir), provider=provider)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Authorization": f"Bearer {API_KEY}"},
        ) as client:
            client.app = app  # type: ignore[attr-defined]
            yield client


@pytest.fixture
async def api_key(sessionmaker: async_sessionmaker[AsyncSession]) -> ApiKey:
    async with sessionmaker() as session:
        return await ensure_key(session, API_KEY, "test")


@pytest.fixture
def worker(
    settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], provider: LLMProvider
) -> Worker:
    return Worker(settings, sessionmaker, LocalStorage(settings.storage_local_dir), provider)


def tiny_pdf(tag: int | str = 0) -> bytes:
    """A real one-page PDF whose bytes differ per ``tag`` (distinct uploads)."""
    from fpdf import FPDF

    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(0, 10, f"document {tag}")
    return bytes(pdf.output())


async def submit(
    client: httpx.AsyncClient, data: bytes, filename: str, **form: Any
) -> httpx.Response:
    headers = {}
    if key := form.pop("idempotency_key", None):
        headers["Idempotency-Key"] = key
    return await client.post(
        "/v1/documents",
        files={"file": (filename, data)},
        data={k: v for k, v in form.items() if v is not None},
        headers=headers,
    )
