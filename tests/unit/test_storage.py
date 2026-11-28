from __future__ import annotations

from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from docai.storage import LocalStorage, ObjectNotFound, S3Storage


async def test_local_roundtrip_and_traversal(tmp_path: Path) -> None:
    s = LocalStorage(tmp_path)
    await s.put("a/b/c.bin", b"hello", "application/octet-stream")
    assert await s.get("a/b/c.bin") == b"hello"
    assert await s.ping()
    await s.delete("a/b/c.bin")
    with pytest.raises(ObjectNotFound):
        await s.get("a/b/c.bin")
    with pytest.raises(ValueError):
        await s.put("../escape", b"x", "text/plain")


async def test_s3_roundtrip() -> None:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="docai-test")
        s = S3Storage("docai-test", client=client)
        assert await s.ping()
        await s.put("k/1", b"data", "application/pdf")
        assert await s.get("k/1") == b"data"
        await s.delete("k/1")
        with pytest.raises(ObjectNotFound):
            await s.get("k/1")
        assert not await S3Storage("missing-bucket", client=client).ping()


class FakeBlobModule:
    """Stands in for `vercel.blob` (same function names and error class)."""

    class BlobNotFoundError(Exception):
        pass

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    async def put_blob(self, pathname: str, body: bytes, **kw: object) -> None:
        self.calls.append(("put", pathname, kw))
        self.objects[pathname] = (body, str(kw.get("content_type")))

    async def get_blob(self, pathname: str, **kw: object) -> object:
        self.calls.append(("get", pathname, kw))
        if pathname not in self.objects:
            raise self.BlobNotFoundError(pathname)
        return type("R", (), {"body": self.objects[pathname][0]})()

    async def delete_blob(self, pathname: str, **kw: object) -> None:
        self.objects.pop(pathname, None)

    async def head_blob(self, pathname: str) -> object:
        if pathname not in self.objects:
            raise self.BlobNotFoundError(pathname)
        return object()


async def test_vercel_blob_storage_uses_private_access() -> None:
    from docai.storage.vercel_blob import VercelBlobStorage

    fake = FakeBlobModule()
    s = VercelBlobStorage("docai", client=fake)
    await s.put("k/1", b"data", "application/pdf")
    assert fake.calls[0] == (
        "put",
        "docai/k/1",
        {"access": "private", "content_type": "application/pdf", "allow_overwrite": True},
    )
    assert await s.get("k/1") == b"data"
    assert fake.calls[-1][2] == {"access": "private"}
    assert await s.ping()
    await s.delete("k/1")
    with pytest.raises(ObjectNotFound):
        await s.get("k/1")
    with pytest.raises(ValueError):
        await s.put("../x", b"", "text/plain")


def test_vercel_blob_sdk_exposes_what_we_use() -> None:
    from vercel import blob

    for name in ("put_blob", "get_blob", "delete_blob", "head_blob", "BlobNotFoundError"):
        assert hasattr(blob, name), name
