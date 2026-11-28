"""``docai`` command line: run the worker, manage API keys."""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from docai.core.config import get_settings
from docai.core.security import generate_key, key_from_plaintext, new_webhook_secret
from docai.db.models import ApiKey


async def ensure_key(
    session: AsyncSession,
    plaintext: str,
    name: str,
    kind: str = "standard",
    rate_limit_per_minute: int | None = None,
) -> ApiKey:
    """Idempotently register a known key (dev bootstrap key, or the playground's demo key)."""
    k = key_from_plaintext(plaintext)
    existing = (
        await session.execute(select(ApiKey).where(ApiKey.key_hash == k.hash))
    ).scalar_one_or_none()
    if existing:
        if existing.kind != kind:  # never silently widen or narrow a key's permissions
            raise ValueError(f"key {k.prefix} already exists with kind={existing.kind}")
        return existing
    key = ApiKey(
        name=name,
        key_prefix=k.prefix,
        key_hash=k.hash,
        kind=kind,
        webhook_secret=new_webhook_secret(),
        rate_limit_per_minute=rate_limit_per_minute or get_settings().default_rate_limit_per_minute,
    )
    session.add(key)
    await session.commit()
    return key


async def _create_key(name: str, rate_limit: int | None, kind: str = "standard") -> None:
    from docai.db.session import make_engine, make_sessionmaker

    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            k = generate_key()
            key = ApiKey(
                name=name,
                key_prefix=k.prefix,
                key_hash=k.hash,
                kind=kind,
                webhook_secret=new_webhook_secret(),
                rate_limit_per_minute=rate_limit or settings.default_rate_limit_per_minute,
            )
            session.add(key)
            await session.commit()
            print(f"api_key:        {k.plaintext}")
            print(f"webhook_secret: {key.webhook_secret}")
            print("Store these now; the API key cannot be shown again.", file=sys.stderr)
    finally:
        await engine.dispose()


async def _run_worker() -> None:
    from docai.core.logging import configure_logging
    from docai.core.telemetry import configure_tracing
    from docai.db.session import make_engine, make_sessionmaker
    from docai.llm import build_provider
    from docai.storage import build_storage
    from docai.worker.runner import Worker

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    configure_tracing(f"{settings.otel_service_name}-worker", settings.otel_enabled)
    engine = make_engine(settings.database_url)
    try:
        worker = Worker(
            settings, make_sessionmaker(engine), build_storage(settings), build_provider(settings)
        )
        await worker.run()
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="docai")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ck = sub.add_parser("create-key", help="create an API key")
    ck.add_argument("--name", required=True)
    ck.add_argument("--rate-limit", type=int, default=None, help="requests per minute")
    ck.add_argument("--kind", choices=["standard", "demo"], default="standard")
    sub.add_parser("worker", help="run the background worker")
    args = parser.parse_args(argv)
    if args.cmd == "create-key":
        asyncio.run(_create_key(args.name, args.rate_limit, args.kind))
    elif args.cmd == "worker":
        asyncio.run(_run_worker())


if __name__ == "__main__":
    main()
