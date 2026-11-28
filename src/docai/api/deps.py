"""FastAPI dependencies: DB session, auth, rate limiting, shared services."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

import structlog
from fastapi import Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from docai.core import ratelimit
from docai.core.config import Settings
from docai.core.security import hash_key
from docai.db.models import ApiKey
from docai.storage import ObjectStorage


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


def get_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_storage(request: Request) -> ObjectStorage:
    storage: ObjectStorage = request.app.state.storage
    return storage


SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
StorageDep = Annotated[ObjectStorage, Depends(get_storage)]


async def require_api_key(
    response: Response,
    session: SessionDep,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> ApiKey:
    token = x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "missing API key (Authorization: Bearer <key> or X-API-Key)",
            headers={"WWW-Authenticate": "Bearer"},
        )
    key = (
        await session.execute(select(ApiKey).where(ApiKey.key_hash == hash_key(token)))
    ).scalar_one_or_none()
    if key is None or key.revoked_at is not None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "invalid or revoked API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    rl = await ratelimit.hit(session, key.id, key.rate_limit_per_minute)
    headers = {
        "X-RateLimit-Limit": str(rl.limit),
        "X-RateLimit-Remaining": str(rl.remaining),
        "X-RateLimit-Reset": str(int(rl.reset_at.timestamp())),
    }
    if not rl.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate limit exceeded",
            headers={**headers, "Retry-After": str(rl.retry_after_s)},
        )
    response.headers.update(headers)
    structlog.contextvars.bind_contextvars(api_key_prefix=key.key_prefix)
    return key


ApiKeyDep = Annotated[ApiKey, Depends(require_api_key)]


async def require_standard_key(api_key: ApiKeyDep) -> ApiKey:
    """Endpoints the public demo proxy must never reach (listing, review, tools, webhooks)."""
    if api_key.kind != "standard":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not available to demo keys")
    return api_key


StandardKeyDep = Annotated[ApiKey, Depends(require_standard_key)]


def visitor_header(
    x_docai_visitor: Annotated[
        str | None, Header(max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ] = None,
) -> str | None:
    return x_docai_visitor


VisitorDep = Annotated[str | None, Depends(visitor_header)]
