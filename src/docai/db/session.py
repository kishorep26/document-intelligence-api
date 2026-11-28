"""Async engine + session factory."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool


def make_engine(url: str, null_pool: bool = False) -> AsyncEngine:
    """Long-running processes keep a small pool. Serverless functions (``null_pool``) open a
    connection per unit of work and rely on the database's pooler (Neon's pgbouncer endpoint),
    because idle pooled connections in frozen function instances would exhaust the server.

    pgbouncer in transaction mode cannot track per-connection prepared statements, so
    asyncpg's statement cache is disabled and statement names are made unique."""
    if null_pool:
        return create_async_engine(
            url,
            poolclass=NullPool,
            connect_args={
                "statement_cache_size": 0,
                "prepared_statement_name_func": lambda: f"__asyncpg_{uuid.uuid4().hex}__",
            },
        )
    return create_async_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with factory() as session:
        yield session
