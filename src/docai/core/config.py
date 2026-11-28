"""Application settings, loaded from environment variables (prefix ``DOCAI_``)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# libpq-style query parameters that asyncpg does not understand.
_DROP_PARAMS = {"channel_binding", "options", "target_session_attrs"}


def normalize_database_url(url: str) -> str:
    """Accept ``postgres://`` / ``postgresql://`` URLs (as Neon and Vercel hand out) and turn
    them into ``postgresql+asyncpg://`` with asyncpg-compatible SSL parameters."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme
    if scheme in ("postgres", "postgresql", "postgresql+psycopg", "postgresql+psycopg2"):
        scheme = "postgresql+asyncpg"
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key in _DROP_PARAMS:
            continue
        if key == "sslmode":
            key = "ssl"  # asyncpg spells it ssl=require
        query.append((key, value))
    return urlunsplit((scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DOCAI_", env_file=".env", extra="ignore", populate_by_name=True
    )

    env: Literal["dev", "test", "prod"] = "dev"
    # On Vercel + Neon the integration injects DATABASE_URL / POSTGRES_URL; those are
    # accepted as fallbacks and normalised to the asyncpg driver.
    database_url: str = Field(
        "postgresql+asyncpg://docai:docai@localhost:5432/docai",
        validation_alias=AliasChoices("DOCAI_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"),
    )
    # Serverless: no connection pool kept between invocations (Neon's pooler does pooling).
    db_null_pool: bool = False

    # Storage
    storage_backend: Literal["local", "s3", "vercel_blob"] = "local"
    storage_local_dir: str = "./data/objects"
    s3_bucket: str = "docai"
    s3_endpoint_url: str | None = None  # set for MinIO / R2 / other S3-compatible stores
    s3_region: str = "us-east-1"
    blob_prefix: str = "docai"

    # Processing: "worker" = long-running `docai worker`; "inline" = the API processes a job
    # inside a request (POST /v1/jobs/{id}/process), for serverless hosts such as Vercel.
    processing_mode: Literal["worker", "inline"] = "worker"

    # LLM
    llm_provider: Literal["anthropic", "openai_compat", "fake"] = "fake"
    anthropic_model: str = "claude-opus-5-5"
    # One effort for both calls (classify + extract).
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 16000
    anthropic_timeout_s: float = 120.0
    anthropic_server_fallbacks: bool = True
    # Any OpenAI-compatible chat-completions API with image input and JSON-schema output.
    # Defaults target Groq's free tier.
    openai_compat_base_url: str = "https://api.groq.com/openai/v1"
    openai_compat_api_key: str | None = Field(
        None,
        validation_alias=AliasChoices("DOCAI_OPENAI_COMPAT_API_KEY", "GROQ_API_KEY"),
    )
    openai_compat_model: str = "qwen/qwen3.8-27b"
    openai_compat_max_tokens: int = 4096
    openai_compat_timeout_s: float = 60.0
    # USD per million tokens. Unset means unknown, which is budgeted at the worst case below.
    openai_compat_price_in: float | None = None
    openai_compat_price_out: float | None = None
    # Price used for any model whose price we don't know, so budgets fail safe.
    unknown_model_price_in: float = 10.0
    unknown_model_price_out: float = 50.0

    # Pipeline
    review_threshold: float = Field(0.80, ge=0.0, le=1.0)
    max_upload_mb: int = 20
    max_image_side_px: int = 2000
    max_image_pixels: int = 40_000_000
    max_output_pixels: int = 25_000_000  # cap for /v1/preprocess/resize output
    max_pdf_pages: int = 50
    prepare_timeout_s: float = 60  # cooperative deadline, see pipeline.preprocess
    preprocess_concurrency: int = 2  # image/PDF decodes running at once per process

    # Queue / worker
    worker_poll_interval_s: float = 0.5
    worker_concurrency: int = 4
    job_max_attempts: int = 3
    job_lock_timeout_s: float = 300  # a lease is reclaimed after this long without a heartbeat
    job_heartbeat_s: float = 30
    # On HTTP 429 a job is re-queued for the provider's retry-after (plus jitter) without
    # using an attempt, at most this many times; then it counts as a normal transient error.
    rate_limit_max_deferrals: int = 20

    # Webhooks
    webhook_timeout_s: float = 10.0
    webhook_max_attempts: int = 12  # ~1 day of retries with the default backoff
    webhook_allow_private_hosts: bool = False

    # API
    default_rate_limit_per_minute: int = 60
    cors_origins: list[str] = ["http://localhost:3000"]
    bootstrap_api_key: str | None = None  # dev convenience; refused when env=prod
    # Key used by the web playground's server-side proxy. Registered as a restricted
    # "demo" key: per-visitor quotas, no listing/review/preprocess/webhooks.
    demo_api_key: str | None = None
    cron_secret: str | None = Field(
        None, validation_alias=AliasChoices("DOCAI_CRON_SECRET", "CRON_SECRET")
    )

    # Spend and abuse controls (all keys share the daily budget)
    daily_budget_usd: float | None = None
    budget_in_flight_estimate_usd: float = 0.05  # reserved per queued/processing job
    demo_docs_per_visitor_per_day: int = 5
    demo_docs_per_ip_per_day: int = 15
    dedupe_samples: bool = True  # sample documents reuse a cached result (costs nothing)

    # Retention: delete jobs, documents, reviews, deliveries and stored files after N hours.
    # 0 disables. Sample-document results are exempt (synthetic data, used as a cache).
    retention_hours: float = 0

    # Observability
    log_level: str = "INFO"
    log_json: bool = True
    otel_enabled: bool = False
    otel_service_name: str = "docai"

    @field_validator("database_url")
    @classmethod
    def _normalize_db(cls, v: str) -> str:
        return normalize_database_url(v)

    @model_validator(mode="after")
    def _no_bootstrap_in_prod(self) -> Settings:
        if self.env == "prod" and self.bootstrap_api_key:
            raise ValueError(
                "DOCAI_BOOTSTRAP_API_KEY must be empty when DOCAI_ENV=prod "
                "(create keys with `docai create-key`, or use DOCAI_DEMO_API_KEY)"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
