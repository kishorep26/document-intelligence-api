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
