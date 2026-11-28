"""FastAPI application factory."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from docai import __version__
from docai.api.routes import documents, health, preprocess, processing, schemas, webhooks
from docai.core.config import Settings, get_settings
from docai.core.limits import BodySizeLimitMiddleware
from docai.core.logging import configure_logging, get_logger
from docai.core.telemetry import configure_tracing, instrument_app
from docai.db.session import make_engine, make_sessionmaker
from docai.llm import build_provider
from docai.llm.base import LLMProvider
from docai.storage import ObjectStorage, build_storage

log = get_logger(__name__)

DESCRIPTION = """
Upload invoices, receipts, ID cards, bank statements or generic forms (PDF or image) and get
validated, structured JSON back.

**Flow:** `POST /v1/documents` returns a job (202) -> poll `GET /v1/jobs/{id}` or receive a
signed webhook -> low-confidence results wait in `GET /v1/review` for a human.

**Auth:** `Authorization: Bearer <api key>` (or `X-API-Key`). Rate-limit state is returned in
`X-RateLimit-*` headers. `POST /v1/documents` honours an `Idempotency-Key` header.
"""


def create_app(
    settings: Settings | None = None,
    *,
    storage: ObjectStorage | None = None,
    provider: LLMProvider | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    configure_tracing(f"{settings.otel_service_name}-api", settings.otel_enabled)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url, null_pool=settings.db_null_pool)
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        app.state.storage = storage or build_storage(settings)
        # Only a process that runs the pipeline needs the LLM client (and its key). In worker
        # mode the API never calls the model, so the key can live on the worker alone.
        inline = settings.processing_mode == "inline"
        app.state.provider = provider or (build_provider(settings) if inline else None)
        if settings.bootstrap_api_key or settings.demo_api_key:
            from docai.cli import ensure_key

            async with app.state.sessionmaker() as session:
                if settings.bootstrap_api_key:
                    await ensure_key(session, settings.bootstrap_api_key, "bootstrap")
                if settings.demo_api_key:
                    await ensure_key(
                        session,
                        settings.demo_api_key,
                        "web-demo",
                        kind="demo",
                        # all visitors share this key; per-visitor quotas apply instead
                        rate_limit_per_minute=max(600, settings.default_rate_limit_per_minute),
                    )
        log.info(
            "api.start",
            version=__version__,
            processing_mode=settings.processing_mode,
            provider=settings.llm_provider if inline else None,
        )
        yield
        await engine.dispose()

    app = FastAPI(
        title="DocAI - Document Intelligence API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
    )
    # Multipart overhead on top of the file itself is small; allow 1 MiB of slack.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=(settings.max_upload_mb + 1) * 2**20)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "X-API-Key", "Idempotency-Key", "Content-Type"],
        expose_headers=[
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "Retry-After",
            "Idempotent-Replayed",
            "X-Request-ID",
        ],
    )

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        if request.url.path not in ("/healthz", "/readyz"):
            log.info(
                "http.request",
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=round((time.perf_counter() - started) * 1000, 1),
            )
        return response

    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(documents.review_router)
    app.include_router(preprocess.router)
    app.include_router(schemas.router)
    app.include_router(webhooks.router)
    app.include_router(processing.router)
    instrument_app(app, settings.otel_enabled)
    return app
