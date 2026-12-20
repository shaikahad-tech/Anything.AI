"""S3 / MinIO helper utilities — synchronous (used from Celery tasks).

Fixes over the original:

* **Nothing is swallowed.** The old bucket bootstrap was
  ``try: head_bucket() except Exception: try: create_bucket() except Exception: pass``,
  so a 403 (credentials without ``s3:CreateBucket``) or an unreachable endpoint
  left the worker believing the bucket existed and every later ``put_object``
  failed somewhere far away with no cause. ``ClientError`` codes are now
  distinguished: *missing* bucket is created, *forbidden* bucket raises with the
  credential problem spelled out.
* **Bucket creation is idempotent and race-safe.** Two workers booting together
  both create the bucket; ``BucketAlreadyOwnedByYou`` / ``BucketAlreadyExists``
  are success, not errors.
* **No object is read into memory.** ``download_blob`` streams in chunks and
  ``upload_file`` uses boto3's managed multipart transfer, so a 200 MB PDF no
  longer costs 200 MB of worker RSS. ``upload_blob`` stays for small in-memory
  payloads (crawlers hold HTML they already have) but is size-checked.
* **Failures carry context.** Every S3 call logs the bucket, key and error code,
  and raises ``S3Error`` rather than leaking a raw botocore exception into a
  Celery traceback.
* **The client is configured for a flaky network.** Bounded connect/read
  timeouts plus standard-mode retries with backoff, path-style addressing (what
  MinIO wants), and a lock so concurrent task threads share one client.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Final

import boto3
import structlog
from botocore.client import BaseClient, Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.response import StreamingBody

log = structlog.get_logger(__name__)

S3_ENDPOINT: Final = os.environ.get("S3_ENDPOINT", "http://localhost:9000")
S3_ACCESS_KEY: Final = os.environ.get("S3_ACCESS_KEY", "minioadmin")
S3_SECRET_KEY: Final = os.environ.get("S3_SECRET_KEY", "minioadmin")
S3_BUCKET: Final = os.environ.get("S3_BUCKET", "rabbithole-blobs")
S3_REGION: Final = os.environ.get("S3_REGION", "us-east-1")

CHUNK_SIZE: Final = 1024 * 1024  # 1 MiB
MAX_INLINE_UPLOAD_BYTES: Final = 64 * 1024 * 1024

_MISSING_BUCKET_CODES: Final = frozenset({"404", "NoSuchBucket", "NotFound"})
_BUCKET_EXISTS_CODES: Final = frozenset({"BucketAlreadyOwnedByYou", "BucketAlreadyExists"})
_MISSING_OBJECT_CODES: Final = frozenset({"404", "NoSuchKey", "NotFound"})

_client: BaseClient | None = None
_client_lock = threading.Lock()
_bucket_ready = False


class S3Error(RuntimeError):
    """Raised when a blob operation cannot be completed; always logged first."""


def _get_s3() -> BaseClient:
    """Return the process-wide S3 client, creating and validating it once."""
    global _client, _bucket_ready
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = boto3.client(
                    "s3",
                    endpoint_url=S3_ENDPOINT,
                    aws_access_key_id=S3_ACCESS_KEY,
                    aws_secret_access_key=S3_SECRET_KEY,
                    region_name=S3_REGION,
                    config=Config(
                        signature_version="s3v4",
                        s3={"addressing_style": "path"},
                        retries={"max_attempts": 3, "mode": "standard"},
                        connect_timeout=5,
                        read_timeout=60,
                        max_pool_connections=10,
                    ),
                )
                _bucket_ready = False
    if not _bucket_ready:
        with _client_lock:
            if not _bucket_ready:
                client = _client
                if client is None:  # pragma: no cover - creation cannot leave None
                    raise S3Error("S3 client initialisation failed")
                _ensure_bucket(client)
                _bucket_ready = True
    client = _client
    if client is None:  # pragma: no cover - creation cannot leave None
        raise S3Error("S3 client initialisation failed")
    return client


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", "")) or "Unknown"


def _ensure_bucket(client: BaseClient) -> None:
    """Verify the bucket exists, creating it only when it is genuinely absent.

    A 403 is *not* "missing" — it means the credentials cannot even look at it,
    and silently creating would fail later with a far more confusing error.
    """
    try:
        client.head_bucket(Bucket=S3_BUCKET)
        return
    except ClientError as exc:
        code = _error_code(exc)
        if code not in _MISSING_BUCKET_CODES:
            log.error(
                "s3.bucket_inaccessible",
                bucket=S3_BUCKET,
                endpoint=S3_ENDPOINT,
                error_code=code,
                error=str(exc),
            )
            raise S3Error(
                f"S3 bucket {S3_BUCKET!r} is not accessible at {S3_ENDPOINT} "
                f"({code}); check S3_ACCESS_KEY/S3_SECRET_KEY permissions."
            ) from exc
    except BotoCoreError as exc:
        log.error(
            "s3.endpoint_unreachable",
            bucket=S3_BUCKET,
            endpoint=S3_ENDPOINT,
            error=str(exc),
        )
        raise S3Error(f"S3 endpoint {S3_ENDPOINT} is unreachable: {exc}") from exc

    log.info("s3.bucket_missing_creating", bucket=S3_BUCKET, endpoint=S3_ENDPOINT)
    try:
        if S3_REGION and S3_REGION != "us-east-1":
            client.create_bucket(
                Bucket=S3_BUCKET,
                CreateBucketConfiguration={"LocationConstraint": S3_REGION},
            )
        else:
            client.create_bucket(Bucket=S3_BUCKET)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _BUCKET_EXISTS_CODES:
            # Another worker won the race; that is success.
            log.info("s3.bucket_created_by_peer", bucket=S3_BUCKET)
            return
        log.error("s3.bucket_create_failed", bucket=S3_BUCKET, error_code=code, error=str(exc))
        raise S3Error(f"Could not create S3 bucket {S3_BUCKET!r}: {code}") from exc
    except BotoCoreError as exc:
        log.error("s3.bucket_create_failed", bucket=S3_BUCKET, error=str(exc))
        raise S3Error(f"Could not create S3 bucket {S3_BUCKET!r}: {exc}") from exc
    log.info("s3.bucket_created", bucket=S3_BUCKET)


def _check_key(key: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise ValueError("S3 object key must be a non-empty string")
    return key


def upload_blob(key: str, data: bytes, content_type: str | None = None) -> str:
    """Upload an in-memory payload and return its key.

    For large payloads prefer :func:`upload_file`, which streams from disk
    instead of materialising the object in the worker's heap.
    """
    key = _check_key(key)
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"upload_blob expects bytes, got {type(data).__name__}")
    if len(data) == 0:
        log.warning("s3.upload_empty_object", bucket=S3_BUCKET, key=key)
    if len(data) > MAX_INLINE_UPLOAD_BYTES:
        raise ValueError(
            f"upload_blob refuses {len(data)} bytes; use upload_file() for large objects"
        )

    extra: dict[str, str] = {}
    if content_type:
        extra["ContentType"] = content_type

    try:
        _get_s3().put_object(Bucket=S3_BUCKET, Key=key, Body=bytes(data), **extra)
    except ClientError as exc:
        code = _error_code(exc)
        log.error(
            "s3.upload_failed",
            bucket=S3_BUCKET,
            key=key,
            size=len(data),
            error_code=code,
            error=str(exc),
        )
        raise S3Error(f"S3 upload of {key!r} failed ({code})") from exc
    except BotoCoreError as exc:
        log.error("s3.upload_failed", bucket=S3_BUCKET, key=key, size=len(data), error=str(exc))
        raise S3Error(f"S3 upload of {key!r} failed: {exc}") from exc

    log.info("s3.uploaded", bucket=S3_BUCKET, key=key, size=len(data))
    return key


def upload_file(key: str, path: str | Path, content_type: str | None = None) -> str:
    """Upload a file from disk using boto3's managed (multipart) transfer."""
    key = _check_key(key)
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"no such file to upload: {source}")

    extra: dict[str, str] = {}
    if content_type:
        extra["ContentType"] = content_type

    try:
        _get_s3().upload_file(
            str(source),
            S3_BUCKET,
            key,
            ExtraArgs=extra or None,
        )
    except (ClientError, BotoCoreError) as exc:
        log.error(
            "s3.upload_file_failed",
            bucket=S3_BUCKET,
            key=key,
            path=str(source),
            error=str(exc),
        )
        raise S3Error(f"S3 upload of {source} -> {key!r} failed: {exc}") from exc

    log.info("s3.uploaded_file", bucket=S3_BUCKET, key=key, path=str(source))
    return key


@contextmanager
def open_blob(key: str) -> Iterator[StreamingBody]:
    """Stream an object without loading it into memory.

    The body is closed on exit; callers iterate ``iter_chunks()`` (or ``read(n)``).
    """
    key = _check_key(key)
    try:
        response = _get_s3().get_object(Bucket=S3_BUCKET, Key=key)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _MISSING_OBJECT_CODES:
            log.warning("s3.object_missing", bucket=S3_BUCKET, key=key, error_code=code)
            raise FileNotFoundError(f"S3 object not found: {key!r}") from exc
        log.error("s3.get_failed", bucket=S3_BUCKET, key=key, error_code=code, error=str(exc))
        raise S3Error(f"S3 read of {key!r} failed ({code})") from exc
    except BotoCoreError as exc:
        log.error("s3.get_failed", bucket=S3_BUCKET, key=key, error=str(exc))
        raise S3Error(f"S3 read of {key!r} failed: {exc}") from exc

    body: StreamingBody = response["Body"]
    try:
        yield body
    finally:
        body.close()


def download_blob(key: str, dest_path: str | Path, chunk_size: int = CHUNK_SIZE) -> int:
    """Stream an object to disk in chunks. Returns the number of bytes written."""
    destination = Path(dest_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open_blob(key) as body, destination.open("wb") as handle:
        for chunk in body.iter_chunks(chunk_size=chunk_size):
            handle.write(chunk)
            written += len(chunk)
    log.info("s3.downloaded", bucket=S3_BUCKET, key=key, path=str(destination), size=written)
    return written


def blob_exists(key: str) -> bool:
    """True when the object exists. Raises S3Error for anything other than 404."""
    key = _check_key(key)
    try:
        _get_s3().head_object(Bucket=S3_BUCKET, Key=key)
        return True
    except ClientError as exc:
        code = _error_code(exc)
        if code in _MISSING_OBJECT_CODES:
            return False
        log.error("s3.head_failed", bucket=S3_BUCKET, key=key, error_code=code, error=str(exc))
        raise S3Error(f"S3 head of {key!r} failed ({code})") from exc
    except BotoCoreError as exc:
        log.error("s3.head_failed", bucket=S3_BUCKET, key=key, error=str(exc))
        raise S3Error(f"S3 head of {key!r} failed: {exc}") from exc


def blob_size(key: str) -> int | None:
    """Content-Length of an object, or None when it does not exist."""
    key = _check_key(key)
    try:
        response = _get_s3().head_object(Bucket=S3_BUCKET, Key=key)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _MISSING_OBJECT_CODES:
            return None
        log.error("s3.head_failed", bucket=S3_BUCKET, key=key, error_code=code, error=str(exc))
        raise S3Error(f"S3 head of {key!r} failed ({code})") from exc
    except BotoCoreError as exc:
        log.error("s3.head_failed", bucket=S3_BUCKET, key=key, error=str(exc))
        raise S3Error(f"S3 head of {key!r} failed: {exc}") from exc
    return int(response.get("ContentLength") or 0)
