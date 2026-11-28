"""Vercel Blob storage backend (private store).

Uses the official ``vercel-blob`` SDK. On Vercel the SDK finds the store through
``BLOB_STORE_ID`` plus the deployment's OIDC token, or through ``BLOB_READ_WRITE_TOKEN``;
locally, ``vercel env pull`` provides the same variables. Objects are written with
``access="private"`` and read back through the API, never exposed by URL.
"""

from __future__ import annotations

from typing import Any

from docai.storage.base import ObjectNotFound


class VercelBlobStorage:
    def __init__(self, prefix: str = "docai", client: Any = None) -> None:
        if client is None:
            from vercel import blob as client
        self._blob = client
        self.prefix = prefix.strip("/")

    def _path(self, key: str) -> str:
        if ".." in key.split("/"):
            raise ValueError(f"invalid storage key: {key!r}")
        return f"{self.prefix}/{key}" if self.prefix else key

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await self._blob.put_blob(
            self._path(key),
            data,
            access="private",
            content_type=content_type,
            allow_overwrite=True,
        )

    async def get(self, key: str) -> bytes:
        try:
            result = await self._blob.get_blob(self._path(key), access="private")
        except self._blob.BlobNotFoundError as exc:
            raise ObjectNotFound(key) from exc
        body: bytes = result.body
        return body

    async def delete(self, key: str) -> None:
        await self._blob.delete_blob(self._path(key))

    async def ping(self) -> bool:
        try:
            await self._blob.head_blob(self._path("__healthcheck__"))
        except self._blob.BlobNotFoundError:
            return True  # store reachable and authorised; the object just doesn't exist
        except Exception:
            return False
        return True
