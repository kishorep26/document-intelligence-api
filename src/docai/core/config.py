"""Application settings, loaded from environment variables (prefix ``DOCAI_``)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DOCAI_", env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+asyncpg://docai:docai@localhost:5432/docai"

    # Storage
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_dir: str = "./data/objects"
    s3_bucket: str = "docai"
    s3_endpoint_url: str | None = None  # set for MinIO / R2 / other S3-compatible stores
    s3_region: str = "us-east-1"

    # LLM
    llm_provider: Literal["anthropic", "fake"] = "fake"
    anthropic_model: str = "claude-opus-5-5"
    # One effort for both calls: changing effort between requests invalidates the prompt cache.
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_tokens: int = 16000
    anthropic_timeout_s: float = 120.0
    anthropic_server_fallbacks: bool = True

    # Pipeline
    review_threshold: float = Field(0.80, ge=0.0, le=1.0)
    max_upload_mb: int = 20
    max_image_side_px: int = 2000
    max_pdf_pages: int = 50
    prepare_timeout_s: float = 60

    # Queue / worker
    worker_poll_interval_s: float = 0.5
    worker_concurrency: int = 4
    job_max_attempts: int = 3
    job_lock_timeout_s: float = 300  # a lease is reclaimed after this long without a heartbeat
    job_heartbeat_s: float = 30

    # Webhooks
    webhook_timeout_s: float = 10.0
    webhook_max_attempts: int = 12  # ~1 day of retries with the default backoff
    webhook_allow_private_hosts: bool = False

    # API
    default_rate_limit_per_minute: int = 60
    cors_origins: list[str] = ["http://localhost:3000"]
    bootstrap_api_key: str | None = None  # dev convenience: create this key at startup

    # Observability
    log_level: str = "INFO"
    log_json: bool = True
    otel_enabled: bool = False
    otel_service_name: str = "docai"


@lru_cache
def get_settings() -> Settings:
    return Settings()
