from __future__ import annotations

from docai.core.config import Settings
from docai.storage.base import ObjectNotFound, ObjectStorage
from docai.storage.local import LocalStorage
from docai.storage.s3 import S3Storage

__all__ = ["LocalStorage", "ObjectNotFound", "ObjectStorage", "S3Storage", "build_storage"]


def build_storage(settings: Settings) -> ObjectStorage:
    if settings.storage_backend == "vercel_blob":
        from docai.storage.vercel_blob import VercelBlobStorage

        return VercelBlobStorage(settings.blob_prefix)
    if settings.storage_backend == "s3":
        return S3Storage(settings.s3_bucket, settings.s3_endpoint_url, settings.s3_region)
    return LocalStorage(settings.storage_local_dir)
