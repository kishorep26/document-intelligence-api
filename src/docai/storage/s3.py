from __future__ import annotations

from typing import Any

import anyio

from docai.storage.base import ObjectNotFound


class S3Storage:
    """S3 / MinIO / R2 storage. boto3 is synchronous, so calls run in a worker thread."""

    def __init__(
        self,
        bucket: str,
        endpoint_url: str | None = None,
        region: str = "us-east-1",
        client: Any = None,
    ) -> None:
        import boto3

        self.bucket = bucket
        self._client = client or boto3.client("s3", endpoint_url=endpoint_url, region_name=region)

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await anyio.to_thread.run_sync(
            lambda: self._client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentType=content_type
            )
        )

    async def get(self, key: str) -> bytes:
        def _get() -> bytes:
            try:
                obj = self._client.get_object(Bucket=self.bucket, Key=key)
            except self._client.exceptions.NoSuchKey as exc:
                raise ObjectNotFound(key) from exc
            body: bytes = obj["Body"].read()
            return body

        return await anyio.to_thread.run_sync(_get)

    async def delete(self, key: str) -> None:
        await anyio.to_thread.run_sync(
            lambda: self._client.delete_object(Bucket=self.bucket, Key=key)
        )

    async def ping(self) -> bool:
        def _ping() -> bool:
            self._client.head_bucket(Bucket=self.bucket)
            return True

        try:
            return await anyio.to_thread.run_sync(_ping)
        except Exception:
            return False
