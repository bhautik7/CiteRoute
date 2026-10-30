"""Raw-object storage: Cloudflare R2 (S3-compatible, via boto3) or a local directory.

Keys are always generated server-side (``<workspace>/<sha256><ext>``); client-supplied
filenames never reach this layer. ``_check_key`` still rejects anything path-like as
defence in depth.
"""

import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from app.config import get_settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_KEY_RE = re.compile(r"^[a-z0-9_-]{1,32}/[a-f0-9]{64}(\.[a-z0-9]{1,8})?$")


class ObjectNotFound(KeyError):
    pass


def _check_key(key: str) -> str:
    if not _KEY_RE.fullmatch(key):
        raise ValueError(f"invalid object key: {key!r}")
    return key


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


class LocalObjectStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        return self.root / _check_key(key)

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique temp file per write so concurrent puts of the same key never share
        # (or truncate) a temp file; the final rename is atomic.
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def get(self, key: str) -> bytes:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            raise ObjectNotFound(key) from None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class R2ObjectStore:
    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def put(self, key: str, data: bytes) -> None:
        self._client.put_object(Bucket=self._bucket, Key=_check_key(key), Body=data)

    def get(self, key: str) -> bytes:
        try:
            obj = self._client.get_object(Bucket=self._bucket, Key=_check_key(key))
        except self._client.exceptions.NoSuchKey:
            raise ObjectNotFound(key) from None
        return obj["Body"].read()

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=_check_key(key))


@lru_cache
def _default_store() -> ObjectStore:
    settings = get_settings()
    if settings.storage_backend == "r2":
        import boto3

        client = boto3.client(
            "s3",
            endpoint_url=settings.r2_endpoint,
            aws_access_key_id=settings.r2_access_key_id,
            aws_secret_access_key=settings.r2_secret_access_key,
            region_name="auto",
        )
        return R2ObjectStore(client, settings.r2_bucket)
    if settings.storage_backend == "local":
        return LocalObjectStore(settings.local_storage_dir)
    raise RuntimeError(f"unknown STORAGE_BACKEND {settings.storage_backend!r}")


def get_object_store() -> ObjectStore:
    """Process-wide store chosen by settings (tests monkeypatch this function)."""
    return _default_store()
