from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from pathlib import Path

import orjson
import structlog

from pawgrab.config import settings

logger = structlog.get_logger()


def _safe_segment(value: str, *, field: str) -> str:
    """Return a key or prefix, rejecting path separators and traversal."""
    if not value or value in (".", "..") or "/" in value or "\\" in value or "\x00" in value:
        raise ValueError(f"unsafe storage {field}: {value!r}")
    return value


class StorageBackend:
    async def store(self, key: str, data: dict, *, prefix: str = "") -> str:
        raise NotImplementedError

    async def retrieve(self, key: str, *, prefix: str = "") -> dict | None:
        raise NotImplementedError

    async def list_keys(self, prefix: str = "") -> list[str]:
        raise NotImplementedError

    async def delete(self, key: str, *, prefix: str = "") -> bool:
        raise NotImplementedError


class FilesystemStorage(StorageBackend):
    def __init__(self, base_dir: str | None = None):
        self._base_dir = Path(base_dir or settings.storage_path)
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str, prefix: str = "") -> Path:
        key = _safe_segment(key, field="key")
        base = self._base_dir
        if prefix:
            prefix = _safe_segment(prefix, field="prefix")
            base = self._base_dir / prefix
            base.mkdir(parents=True, exist_ok=True)
        path = (base / f"{key}.json").resolve()

        if not path.is_relative_to(self._base_dir.resolve()):
            raise ValueError(f"storage path escapes base dir: {key!r}")
        return path

    async def store(self, key: str, data: dict, *, prefix: str = "") -> str:
        path = self._path(key, prefix)
        body = orjson.dumps(data, option=orjson.OPT_INDENT_2)

        def _write():
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_bytes(body)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)

        await asyncio.to_thread(_write)
        logger.debug("file_stored", path=str(path))
        return str(path)

    async def retrieve(self, key: str, *, prefix: str = "") -> dict | None:
        path = self._path(key, prefix)
        if not path.exists():
            return None
        try:
            raw = await asyncio.to_thread(path.read_bytes)
            return orjson.loads(raw)
        except Exception as exc:
            logger.warning("file_read_failed", path=str(path), error=str(exc))
            return None

    async def list_keys(self, prefix: str = "") -> list[str]:
        d = self._base_dir / _safe_segment(prefix, field="prefix") if prefix else self._base_dir
        if not d.exists():
            return []

        def _glob():
            return [f.stem for f in sorted(d.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)]

        return await asyncio.to_thread(_glob)

    async def delete(self, key: str, *, prefix: str = "") -> bool:
        path = self._path(key, prefix)

        def _delete():
            if path.exists():
                path.unlink()
                return True
            return False

        return await asyncio.to_thread(_delete)


class S3Storage(StorageBackend):
    def __init__(self):
        self._bucket = settings.s3_bucket
        self._prefix = settings.s3_prefix
        self._client = None

    def _get_client(self):
        if self._client is None:
            import boto3

            kwargs = {}
            if settings.s3_endpoint_url:
                kwargs["endpoint_url"] = settings.s3_endpoint_url
            if settings.s3_access_key:
                kwargs["aws_access_key_id"] = settings.s3_access_key
                kwargs["aws_secret_access_key"] = settings.s3_secret_key
            self._client = boto3.client("s3", region_name=settings.s3_region, **kwargs)
        return self._client

    def _s3_key(self, key: str, prefix: str = "") -> str:
        parts = [self._prefix, _safe_segment(prefix, field="prefix") if prefix else "", f"{_safe_segment(key, field='key')}.json"]
        return "/".join(p for p in parts if p)

    async def store(self, key: str, data: dict, *, prefix: str = "") -> str:
        s3_key = self._s3_key(key, prefix)
        body = orjson.dumps(data, option=orjson.OPT_INDENT_2)
        await asyncio.to_thread(
            self._get_client().put_object,
            Bucket=self._bucket,
            Key=s3_key,
            Body=body,
            ContentType="application/json",
        )
        logger.debug("s3_stored", bucket=self._bucket, key=s3_key)
        return f"s3://{self._bucket}/{s3_key}"

    async def retrieve(self, key: str, *, prefix: str = "") -> dict | None:
        s3_key = self._s3_key(key, prefix)
        try:
            raw = await asyncio.to_thread(lambda: self._get_client().get_object(Bucket=self._bucket, Key=s3_key)["Body"].read())
            return orjson.loads(raw)
        except Exception as exc:
            if "NoSuchKey" not in f"{type(exc).__name__} {exc}":
                logger.warning("s3_read_failed", key=s3_key, error=str(exc))
            return None

    async def list_keys(self, prefix: str = "") -> list[str]:
        full_prefix = "".join(f"{p}/" for p in [self._prefix, _safe_segment(prefix, field="prefix") if prefix else ""] if p)

        def _list() -> list[str]:
            client = self._get_client()
            keys: list[str] = []
            token: dict[str, str] = {}
            while True:
                resp = client.list_objects_v2(Bucket=self._bucket, Prefix=full_prefix, Delimiter="/", **token)
                names = (obj["Key"].rsplit("/", 1)[-1] for obj in resp.get("Contents", []))
                keys.extend(name[:-5] for name in names if name.endswith(".json"))
                if not resp.get("IsTruncated"):
                    return keys
                token = {"ContinuationToken": resp["NextContinuationToken"]}

        try:
            return await asyncio.to_thread(_list)
        except Exception as exc:
            logger.warning("s3_list_failed", prefix=full_prefix, error=str(exc))
            return []

    async def delete(self, key: str, *, prefix: str = "") -> bool:
        s3_key = self._s3_key(key, prefix)
        try:
            await asyncio.to_thread(
                self._get_client().delete_object,
                Bucket=self._bucket,
                Key=s3_key,
            )
            return True
        except Exception as exc:
            logger.warning("s3_delete_failed", key=s3_key, error=str(exc))
            return False


_storage: StorageBackend | None = None


def get_storage() -> StorageBackend:
    """Get the configured storage backend."""
    global _storage
    if _storage is None:
        _storage = S3Storage() if settings.storage_backend == "s3" else FilesystemStorage()
    return _storage


async def persist_result(prefix: str, key: str, result: dict) -> str | None:
    """Store a result if storage is enabled.

    @return str - where it was stored, or None
    """
    if not settings.storage_backend:
        return None
    try:
        return await get_storage().store(key, result, prefix=prefix)
    except Exception as exc:
        logger.warning("persist_failed", prefix=prefix, key=key, error=str(exc))
        return None


_MAX_PENDING = 100
_WRITERS = 4
_DRAIN_TIMEOUT_S = 10.0
_pending: set[asyncio.Task] = set()
_writers = asyncio.Semaphore(_WRITERS)


def save_later(prefix: str, url: str, result: dict, *, job_id: str | None = None) -> None:
    """Save a result in the background if storage is enabled.

    @param job_id str - keeps one file per URL of the job; without it each save gets its own file
    """
    global _writers
    if not settings.storage_backend:
        return
    if len(_pending) >= _MAX_PENDING:
        logger.warning("persist_skipped", prefix=prefix, reason="storage is too slow", pending=len(_pending))
        return
    if not _pending:
        _writers = asyncio.Semaphore(_WRITERS)
    name = hashlib.sha256(url.encode()).hexdigest()[:16]
    key = f"{job_id}_{name}" if job_id else f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}_{name}_{uuid.uuid4().hex[:8]}"

    async def save() -> None:
        async with _writers:
            await persist_result(prefix, key, result)

    task = asyncio.create_task(save())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Give unfinished saves a moment before the process exits."""
    if _pending:
        await asyncio.wait(set(_pending), timeout=_DRAIN_TIMEOUT_S)
