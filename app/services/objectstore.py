"""Swappable object storage for uploaded bot archives.

The Docker build context always has to exist on local disk, so this layer archives
the original upload and can restore it if the local copy is lost. Backends:

* ``local`` (default): copies into ``DATA_DIR/objects``. Works on any disk, including
  an EC2 EBS volume.
* ``s3``: any S3-compatible bucket (AWS S3, MinIO). Optional; nothing else in the
  platform depends on it.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Protocol

from ..config import get_settings

settings = get_settings()


class ObjectStore(Protocol):
    name: str

    def put_file(self, local_path: Path, key: str) -> str: ...
    def get_file(self, key: str, local_path: Path) -> bool: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...


class LocalObjectStore:
    name = "local"

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (settings.data_dir / "objects")
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        clean = key.replace("\\", "/").lstrip("/")
        if ".." in clean.split("/"):
            raise ValueError("invalid object key")
        return self.root / clean

    def put_file(self, local_path: Path, key: str) -> str:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, target)
        return key

    def get_file(self, key: str, local_path: Path) -> bool:
        source = self._path(key)
        if not source.exists():
            return False
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, local_path)
        return True

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3ObjectStore:
    """S3-compatible store; enabled with DAMAR_STORAGE_BACKEND=s3."""

    name = "s3"

    def __init__(self, bucket: str | None = None, prefix: str | None = None) -> None:
        import boto3  # imported lazily so the local backend needs no AWS dependency

        self.bucket = bucket or settings.s3_bucket
        if not self.bucket:
            raise RuntimeError("DAMAR_S3_BUCKET is required for the s3 storage backend")
        self.prefix = (prefix if prefix is not None else settings.s3_prefix).strip("/")
        self.client = boto3.client("s3", region_name=settings.s3_region or None)

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put_file(self, local_path: Path, key: str) -> str:
        self.client.upload_file(str(local_path), self.bucket, self._key(key))
        return key

    def get_file(self, key: str, local_path: Path) -> bool:
        try:
            local_path.parent.mkdir(parents=True, exist_ok=True)
            self.client.download_file(self.bucket, self._key(key), str(local_path))
            return True
        except Exception:  # noqa: BLE001 - missing object is a normal outcome
            return False

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except Exception:  # noqa: BLE001
            return False

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))


def get_store() -> ObjectStore:
    backend = (settings.storage_backend or "local").lower()
    if backend == "s3":
        return S3ObjectStore()
    return LocalObjectStore()
