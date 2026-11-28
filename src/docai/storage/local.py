from __future__ import annotations

from pathlib import Path

import anyio

from docai.storage.base import ObjectNotFound


class LocalStorage:
    """Stores objects as files under ``root``. Keys are validated to stay inside ``root``."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError(f"invalid storage key: {key!r}")
        return path

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        path = self._path(key)
        await anyio.to_thread.run_sync(lambda: path.parent.mkdir(parents=True, exist_ok=True))
        tmp = path.with_suffix(path.suffix + ".tmp")
        await anyio.Path(tmp).write_bytes(data)
        await anyio.to_thread.run_sync(tmp.replace, path)  # atomic rename

    async def get(self, key: str) -> bytes:
        path = anyio.Path(self._path(key))
        if not await path.exists():
            raise ObjectNotFound(key)
        return await path.read_bytes()

    async def delete(self, key: str) -> None:
        path = anyio.Path(self._path(key))
        if await path.exists():
            await path.unlink()

    async def ping(self) -> bool:
        return await anyio.Path(self.root).is_dir()
