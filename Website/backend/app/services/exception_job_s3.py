"""S3 helpers for exception job input files.

Layout:
  Toll Analytics Files/{plaza_folder}/{job_uuid}/{slot}/{filename}
"""

from __future__ import annotations

import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO

logger = logging.getLogger(__name__)

try:
    from boto3.s3.transfer import TransferConfig
except ImportError:  # pragma: no cover
    TransferConfig = None  # type: ignore[misc, assignment]

try:
    import boto3
except ImportError as exc:  # pragma: no cover
    boto3 = None  # type: ignore[assignment]
    _BOTO3_IMPORT_ERROR = exc
else:
    _BOTO3_IMPORT_ERROR = None

S3_ROOT_PREFIX = "Toll Analytics Files"
IHMCL_SCRAPE_CACHE_PREFIX = f"{S3_ROOT_PREFIX}/shared/ihmcl-scrape-cache/"
IHMCL_SCRAPE_CACHE_RETENTION_DAYS = 60
PERMIT_SCRAPE_CACHE_PREFIX = f"{S3_ROOT_PREFIX}/shared/permit-scrape-cache/"
PERMIT_SCRAPE_CACHE_RETENTION_DAYS = 60
SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES = 10 * 1024 * 1024
# Stored in s3_key when PUBLISH_EXCEPTION_RESULTS=0 (file stays on disk).
LOCAL_OBJECT_PREFIX = "local:"

# Keep local names short — deep Exempt portal paths easily hit Windows MAX_PATH (260).
_MAX_LOCAL_STEM = 48


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required env var: {name}")
    return value


def _safe_folder(value: str) -> str:
    text = re.sub(r"[\\/]+", "_", str(value or "").strip())
    text = re.sub(r"[^\w.\- ]+", "_", text).strip(" ._")
    return text or "unknown"


def _safe_filename(value: str) -> str:
    name = Path(str(value or "file")).name
    name = re.sub(r"[^\w.\- ()+]+", "_", name).strip(" ._")
    return name or "file.bin"


def shorten_local_filename(value: str) -> str:
    """Truncate long stems so downloads under deep Windows paths stay < MAX_PATH."""
    name = _safe_filename(value)
    path = Path(name)
    stem = path.stem[:_MAX_LOCAL_STEM].rstrip(" ._") or "file"
    suffix = path.suffix[:16] if path.suffix else ""
    return f"{stem}{suffix}"


def s3_client(*, bypass_proxy: bool = True):
    if boto3 is None:
        raise RuntimeError(
            "boto3 is required for S3. "
            f"Install it in this environment. ({_BOTO3_IMPORT_ERROR})"
        )
    from botocore.config import Config

    region = _require_env("AWS_REGION")
    # Regional endpoint + SigV4 so browser PUTs match the signed host/region.
    # S3 uses direct AWS endpoints by default; pass bypass_proxy=False only for
    # deployments that intentionally require their process-level HTTP proxy.
    client_config = Config(
        signature_version="s3v4",
        s3={"addressing_style": "virtual"},
        connect_timeout=15,
        read_timeout=60,
        retries={"mode": "standard", "total_max_attempts": 3},
        **({"proxies": {}} if bypass_proxy else {}),
    )
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        aws_access_key_id=_require_env("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=_require_env("AWS_SECRET_ACCESS_KEY"),
        config=client_config,
    )


def bucket_name() -> str:
    return _require_env("AWS_S3_BUCKET_NAME")


def object_url(bucket: str, region: str, key: str) -> str:
    region = (region or "us-east-1").strip()
    if region == "us-east-1":
        return f"https://{bucket}.s3.amazonaws.com/{key}"
    return f"https://{bucket}.s3.{region}.amazonaws.com/{key}"


def build_input_key(
    *,
    plaza_name: str,
    job_uuid: str,
    slot: str,
    original_file_name: str,
) -> str:
    plaza_folder = _safe_folder(plaza_name)
    job_folder = _safe_folder(job_uuid)
    slot_folder = _safe_folder(slot)
    file_name = _safe_filename(original_file_name)
    return f"{S3_ROOT_PREFIX}/{plaza_folder}/{job_folder}/{slot_folder}/{file_name}"


def build_job_output_key(
    *,
    plaza_name: str,
    job_uuid: str,
    original_file_name: str,
) -> str:
    """Job-owned exception output key, independent of calendar month."""
    plaza_folder = _safe_folder(plaza_name)
    job_folder = _safe_folder(job_uuid)
    file_name = _safe_filename(original_file_name)
    stamp = uuid.uuid4().hex[:8]
    return (
        f"{S3_ROOT_PREFIX}/{plaza_folder}/{job_folder}/outputs/"
        f"{stamp}_{file_name}"
    )


def job_input_key_prefix(*, plaza_name: str, job_uuid: str) -> str:
    """Prefix for all input objects belonging to one job (used to validate completes)."""
    plaza_folder = _safe_folder(plaza_name)
    job_folder = _safe_folder(job_uuid)
    return f"{S3_ROOT_PREFIX}/{plaza_folder}/{job_folder}/"


def build_monthly_input_key(
    *,
    plaza_name: str,
    year: int,
    month: int,
    slot: str,
    original_file_name: str,
) -> str:
    """
    Toll Analytics Files/{plaza}/monthly/{YYYY-MM}/{slot}/{unique}_{filename}
    Shared across one-click pipeline programs for that period.
    """
    plaza_folder = _safe_folder(plaza_name)
    period = f"{int(year):04d}-{int(month):02d}"
    slot_folder = _safe_folder(slot)
    unique = uuid.uuid4().hex[:8]
    file_name = _safe_filename(original_file_name)
    return (
        f"{S3_ROOT_PREFIX}/{plaza_folder}/monthly/{period}/"
        f"{slot_folder}/{unique}_{file_name}"
    )


def monthly_input_key_prefix(*, plaza_name: str, year: int, month: int) -> str:
    plaza_folder = _safe_folder(plaza_name)
    period = f"{int(year):04d}-{int(month):02d}"
    return f"{S3_ROOT_PREFIX}/{plaza_folder}/monthly/{period}/"


def input_range_key_prefix(*, plaza_name: str, input_set_uuid: str) -> str:
    plaza_folder = _safe_folder(plaza_name)
    set_folder = _safe_folder(input_set_uuid)
    return f"{S3_ROOT_PREFIX}/{plaza_folder}/input-ranges/{set_folder}/"


def build_input_range_key(
    *,
    plaza_name: str,
    input_set_uuid: str,
    slot: str,
    original_file_name: str,
) -> str:
    prefix = input_range_key_prefix(plaza_name=plaza_name, input_set_uuid=input_set_uuid)
    slot_folder = _safe_folder(slot)
    return f"{prefix}{slot_folder}/{uuid.uuid4().hex[:12]}_{_safe_filename(original_file_name)}"


def presign_input_range_put_upload(
    *,
    plaza_name: str,
    input_set_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
    expires_in: int = 7200,
) -> dict:
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_input_range_key(
        plaza_name=plaza_name,
        input_set_uuid=input_set_uuid,
        slot=slot,
        original_file_name=original_file_name,
    )
    ctype = str(content_type or "").strip()
    params: dict = {"Bucket": bucket, "Key": key}
    if ctype:
        params["ContentType"] = ctype
    ttl = max(60, int(expires_in))
    upload_url = s3_client().generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=ttl,
        HttpMethod="PUT",
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "upload_url": upload_url,
        "content_type": ctype or None,
        "expires_in": ttl,
    }


def upload_input_range_bytes(
    *,
    body: bytes,
    plaza_name: str,
    input_set_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_input_range_key(
        plaza_name=plaza_name,
        input_set_uuid=input_set_uuid,
        slot=slot,
        original_file_name=original_file_name,
    )
    s3_client().put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType=str(content_type or "application/octet-stream"),
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": len(body),
    }


def upload_input_range_stream(
    *,
    fileobj: BinaryIO,
    plaza_name: str,
    input_set_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    """Store a seekable input range stream without materializing it in RAM."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_input_range_key(
        plaza_name=plaza_name,
        input_set_uuid=input_set_uuid,
        slot=slot,
        original_file_name=original_file_name,
    )
    extra = {"ContentType": str(content_type)} if content_type else None
    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    counter = _CountingReader(fileobj)
    client = s3_client()
    transfer_cfg = _multipart_transfer_config()
    if transfer_cfg is not None:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra, Config=transfer_cfg)
    else:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra)
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": counter.bytes_read,
    }


def presign_monthly_put_upload(
    *,
    plaza_name: str,
    year: int,
    month: int,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
    expires_in: int = 7200,
) -> dict:
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_monthly_input_key(
        plaza_name=plaza_name,
        year=year,
        month=month,
        slot=slot,
        original_file_name=original_file_name,
    )
    params: dict = {"Bucket": bucket, "Key": key}
    ctype = str(content_type or "").strip()
    if ctype:
        params["ContentType"] = ctype
    client = s3_client()
    upload_url = client.generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=max(60, int(expires_in)),
        HttpMethod="PUT",
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "upload_url": upload_url,
        "content_type": ctype or None,
        "expires_in": max(60, int(expires_in)),
    }


def presign_put_upload(
    *,
    plaza_name: str,
    job_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
    expires_in: int = 7200,
) -> dict:
    """
    Create a browser-direct PUT URL for an exception-job input object.
    Client must send the same Content-Type header that was signed (if any).
    """
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    if str(slot).strip().lower() == "outputs":
        # Preserve every output upload, including retries of the same job UUID.
        key = build_job_output_key(
            plaza_name=plaza_name,
            job_uuid=job_uuid,
            original_file_name=original_file_name,
        )
    else:
        key = build_input_key(
            plaza_name=plaza_name,
            job_uuid=job_uuid,
            slot=slot,
            original_file_name=original_file_name,
        )
    params: dict = {"Bucket": bucket, "Key": key}
    ctype = str(content_type or "").strip()
    if ctype:
        params["ContentType"] = ctype

    client = s3_client()
    upload_url = client.generate_presigned_url(
        "put_object",
        Params=params,
        ExpiresIn=max(60, int(expires_in)),
        HttpMethod="PUT",
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "upload_url": upload_url,
        "content_type": ctype or None,
        "expires_in": max(60, int(expires_in)),
    }


def head_object_size(s3_key: str) -> int | None:
    """Return object size in bytes, or None if missing / unreachable."""
    client = s3_client()
    try:
        meta = client.head_object(Bucket=bucket_name(), Key=s3_key)
    except Exception:  # noqa: BLE001
        return None
    size = meta.get("ContentLength")
    return int(size) if size is not None else None


def is_local_object_key(s3_key: str) -> bool:
    return str(s3_key or "").strip().startswith(LOCAL_OBJECT_PREFIX)


def local_object_path(s3_key: str) -> Path:
    return Path(str(s3_key).strip()[len(LOCAL_OBJECT_PREFIX) :])


def s3_key_confirmed_missing(s3_key: str) -> bool | None:
    """
    True = object definitely not in S3 (404 / NoSuchKey).
    False = object exists.
    None = could not tell (network / auth / other) — do not treat as missing.
    """
    from botocore.exceptions import ClientError

    key = str(s3_key or "").strip()
    if not key:
        return True
    if is_local_object_key(key):
        return not local_object_path(key).is_file()
    client = s3_client()
    try:
        client.head_object(Bucket=bucket_name(), Key=key)
        return False
    except ClientError as exc:
        code = str((exc.response or {}).get("Error", {}).get("Code", "") or "")
        http = (exc.response or {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"404", "NoSuchKey", "NotFound"} or http == 404:
            return True
        logger.warning(
            "S3 head inconclusive for %s (code=%s http=%s)", key, code, http
        )
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("S3 head failed for %s: %s", key, exc)
        return None


class _CountingReader:
    """Wrap a file-like object and track total bytes read for S3 uploads."""

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self.bytes_read += len(chunk)
        return chunk

    def __getattr__(self, name: str):
        return getattr(self._raw, name)


def _multipart_transfer_config() -> TransferConfig | None:
    if TransferConfig is None:
        return None
    chunk = 8 * 1024 * 1024
    return TransferConfig(
        multipart_threshold=chunk,
        multipart_chunksize=chunk,
        max_concurrency=4,
        use_threads=True,
    )


def upload_stream(
    *,
    fileobj: BinaryIO,
    plaza_name: str,
    job_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
    content_length: int | None = None,
) -> dict:
    """Stream upload to S3 (multipart for large files). Does not load whole file in RAM."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_input_key(
        plaza_name=plaza_name,
        job_uuid=job_uuid,
        slot=slot,
        original_file_name=original_file_name,
    )
    extra: dict = {}
    if content_type:
        extra["ContentType"] = content_type

    if hasattr(fileobj, "seek"):
        fileobj.seek(0)

    counter = _CountingReader(fileobj)
    client = s3_client()
    transfer_cfg = _multipart_transfer_config()
    if transfer_cfg is not None:
        client.upload_fileobj(
            counter,
            bucket,
            key,
            ExtraArgs=extra or None,
            Config=transfer_cfg,
        )
    else:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra or None)

    size = counter.bytes_read
    if size <= 0 and content_length is not None and content_length > 0:
        size = int(content_length)

    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": size,
    }


def upload_reference_stream(
    *,
    fileobj: BinaryIO,
    plaza_name: str,
    kind: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    """Store a plaza rates or approved-exemption workbook."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    file_name = _safe_folder(Path(original_file_name).name) or "file.xlsx"
    key = (
        f"{S3_ROOT_PREFIX}/{_safe_folder(plaza_name)}/reference/"
        f"{_safe_folder(kind)}/{uuid.uuid4().hex[:10]}_{file_name}"
    )
    extra: dict = {}
    if content_type:
        extra["ContentType"] = content_type
    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    counter = _CountingReader(fileobj)
    client = s3_client()
    transfer_cfg = _multipart_transfer_config()
    if transfer_cfg is not None:
        client.upload_fileobj(
            counter,
            bucket,
            key,
            ExtraArgs=extra or None,
            Config=transfer_cfg,
        )
    else:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra or None)
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": counter.bytes_read,
    }


def upload_bytes(
    *,
    body: bytes,
    plaza_name: str,
    job_uuid: str,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    import io

    return upload_stream(
        fileobj=io.BytesIO(body),
        plaza_name=plaza_name,
        job_uuid=job_uuid,
        slot=slot,
        original_file_name=original_file_name,
        content_type=content_type,
        content_length=len(body),
    )


def upload_ihmcl_scrape_cache(*, body: bytes, original_file_name: str) -> dict:
    """Store a shared, short-lived IHMCL scrape delta for later E05 jobs."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = (
        f"{IHMCL_SCRAPE_CACHE_PREFIX}{stamp}_{uuid.uuid4().hex[:12]}_"
        f"{_safe_filename(original_file_name)}"
    )
    client = s3_client()
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
            if Path(original_file_name).suffix.lower() in {".xlsx", ".xlsm"}
            else "text/csv"
        ),
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": len(body),
    }


def _upload_scrape_cache_file(
    *, prefix: str, file_path: Path, original_file_name: str
) -> dict:
    """Stream a compacted scrape cache file into its shared S3 prefix."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"{prefix}{stamp}_{uuid.uuid4().hex[:12]}_{_safe_filename(original_file_name)}"
    client = s3_client()
    suffix = path.suffix.lower()
    content_type = (
        "text/csv"
        if suffix == ".csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    client.upload_file(
        str(path),
        bucket,
        key,
        ExtraArgs={"ContentType": content_type},
    )
    size = path.stat().st_size
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": size,
    }


def upload_ihmcl_scrape_cache_file(*, file_path: Path, original_file_name: str) -> dict:
    return _upload_scrape_cache_file(
        prefix=IHMCL_SCRAPE_CACHE_PREFIX,
        file_path=file_path,
        original_file_name=original_file_name,
    )


def list_ihmcl_scrape_cache_objects(
    *, retention_days: int = IHMCL_SCRAPE_CACHE_RETENTION_DAYS
) -> list[dict]:
    """List cache objects still within the configured retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))
    client = s3_client()
    paginator = client.get_paginator("list_objects_v2")
    objects: list[dict] = []
    for page in paginator.paginate(
        Bucket=bucket_name(),
        Prefix=IHMCL_SCRAPE_CACHE_PREFIX,
    ):
        for item in page.get("Contents") or []:
            modified = item.get("LastModified")
            if modified is None:
                continue
            if modified.tzinfo is None:
                modified = modified.replace(tzinfo=timezone.utc)
            if modified >= cutoff:
                objects.append(item)
    objects.sort(key=lambda item: item["LastModified"])
    return objects


def cleanup_expired_ihmcl_scrape_cache(
    *, retention_days: int = IHMCL_SCRAPE_CACHE_RETENTION_DAYS
) -> int:
    """Delete shared IHMCL cache objects older than the retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))
    client = s3_client()
    paginator = client.get_paginator("list_objects_v2")
    expired: list[str] = []
    for page in paginator.paginate(
        Bucket=bucket_name(),
        Prefix=IHMCL_SCRAPE_CACHE_PREFIX,
    ):
        for item in page.get("Contents") or []:
            modified = item.get("LastModified")
            if modified is None:
                continue
            if modified.tzinfo is None:
                modified = modified.replace(tzinfo=timezone.utc)
            size = int(item.get("Size") or 0)
            if (
                modified < cutoff
                and size >= SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES
                and item.get("Key")
            ):
                expired.append(item["Key"])
    delete_keys(expired)
    return len(expired)


def upload_permit_scrape_cache(*, body: bytes, original_file_name: str) -> dict:
    """Store a shared, short-lived permit scrape delta for later E06 jobs."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = (
        f"{PERMIT_SCRAPE_CACHE_PREFIX}{stamp}_{uuid.uuid4().hex[:12]}_"
        f"{_safe_filename(original_file_name)}"
    )
    suffix = Path(original_file_name).suffix.lower()
    content_type = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if suffix in {".xlsx", ".xlsm"}
        else "text/csv"
        if suffix == ".csv"
        else "application/octet-stream"
    )
    client = s3_client()
    client.put_object(
        Bucket=bucket,
        Key=key,
        Body=body,
        ContentType=content_type,
    )
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": len(body),
    }


def upload_permit_scrape_cache_file(*, file_path: Path, original_file_name: str) -> dict:
    return _upload_scrape_cache_file(
        prefix=PERMIT_SCRAPE_CACHE_PREFIX,
        file_path=file_path,
        original_file_name=original_file_name,
    )


def list_permit_scrape_cache_objects(
    *, retention_days: int = PERMIT_SCRAPE_CACHE_RETENTION_DAYS
) -> list[dict]:
    """List permit cache objects still within the configured retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))
    client = s3_client()
    paginator = client.get_paginator("list_objects_v2")
    objects: list[dict] = []
    for page in paginator.paginate(
        Bucket=bucket_name(),
        Prefix=PERMIT_SCRAPE_CACHE_PREFIX,
    ):
        for item in page.get("Contents") or []:
            modified = item.get("LastModified")
            if modified is None:
                continue
            if modified.tzinfo is None:
                modified = modified.replace(tzinfo=timezone.utc)
            if modified >= cutoff:
                objects.append(item)
    return sorted(objects, key=lambda item: item["LastModified"])


def cleanup_expired_permit_scrape_cache(
    *, retention_days: int = PERMIT_SCRAPE_CACHE_RETENTION_DAYS
) -> int:
    """Delete shared permit cache objects older than the retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))
    client = s3_client()
    paginator = client.get_paginator("list_objects_v2")
    expired: list[str] = []
    for page in paginator.paginate(
        Bucket=bucket_name(),
        Prefix=PERMIT_SCRAPE_CACHE_PREFIX,
    ):
        for item in page.get("Contents") or []:
            modified = item.get("LastModified")
            if modified is None:
                continue
            if modified.tzinfo is None:
                modified = modified.replace(tzinfo=timezone.utc)
            size = int(item.get("Size") or 0)
            if (
                modified < cutoff
                and size >= SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES
                and item.get("Key")
            ):
                expired.append(item["Key"])
    delete_keys(expired)
    return len(expired)


def upload_monthly_bytes(
    *,
    body: bytes,
    plaza_name: str,
    year: int,
    month: int,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    """Store a shared File Upload monthly input (e.g. imported from IDR)."""
    import io

    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_monthly_input_key(
        plaza_name=plaza_name,
        year=year,
        month=month,
        slot=slot,
        original_file_name=original_file_name,
    )
    extra: dict = {}
    if content_type:
        extra["ContentType"] = content_type
    counter = _CountingReader(io.BytesIO(body))
    client = s3_client()
    transfer_cfg = _multipart_transfer_config()
    if transfer_cfg is not None:
        client.upload_fileobj(
            counter,
            bucket,
            key,
            ExtraArgs=extra or None,
            Config=transfer_cfg,
        )
    else:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra or None)
    size = counter.bytes_read or len(body)
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": size,
    }


def upload_monthly_stream(
    *,
    fileobj: BinaryIO,
    plaza_name: str,
    year: int,
    month: int,
    slot: str,
    original_file_name: str,
    content_type: str | None = None,
) -> dict:
    """Store a monthly input stream without buffering its full contents."""
    bucket = bucket_name()
    region = _require_env("AWS_REGION")
    key = build_monthly_input_key(
        plaza_name=plaza_name,
        year=year,
        month=month,
        slot=slot,
        original_file_name=original_file_name,
    )
    extra = {"ContentType": str(content_type)} if content_type else None
    if hasattr(fileobj, "seek"):
        fileobj.seek(0)
    counter = _CountingReader(fileobj)
    client = s3_client()
    transfer_cfg = _multipart_transfer_config()
    if transfer_cfg is not None:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra, Config=transfer_cfg)
    else:
        client.upload_fileobj(counter, bucket, key, ExtraArgs=extra)
    return {
        "bucket": bucket,
        "s3_key": key,
        "file_url": object_url(bucket, region, key),
        "file_size_bytes": counter.bytes_read,
    }


def _unique_sibling(path: Path) -> Path:
    stem = path.stem[:_MAX_LOCAL_STEM].rstrip(" ._") or "file"
    return path.with_name(f"{stem}_{uuid.uuid4().hex[:6]}{path.suffix}")


def _win_long_path(path: Path) -> str:
    r"""Prefix \\?\ so Windows can open paths near/over MAX_PATH."""
    resolved = str(path.resolve())
    if os.name == "nt" and not resolved.startswith("\\\\?\\"):
        if resolved.startswith("\\\\"):
            return "\\\\?\\UNC\\" + resolved.lstrip("\\")
        return "\\\\?\\" + resolved
    return resolved


def _download_bytes_to_file(s3_key: str, dest: Path) -> Path:
    """Stream S3 object into dest with an explicit open/close (no boto rename)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    client = s3_client()
    with open(_win_long_path(dest), "wb") as out_fh:
        client.download_fileobj(bucket_name(), s3_key, out_fh)
        out_fh.flush()
        try:
            os.fsync(out_fh.fileno())
        except OSError:
            pass
    return dest


def _is_retryable_download_error(exc: Exception) -> bool:
    """Return whether a failed S3 download may succeed on a later attempt."""
    from botocore.exceptions import BotoCoreError, ClientError

    if isinstance(exc, ClientError):
        response = exc.response or {}
        code = str(response.get("Error", {}).get("Code", ""))
        status = int(response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return status >= 500 or code in {
            "RequestTimeout",
            "RequestTimeoutException",
            "SlowDown",
            "Throttling",
            "ThrottlingException",
            "InternalError",
            "ServiceUnavailable",
        }
    if isinstance(exc, BotoCoreError):
        return True
    return isinstance(exc, (ConnectionError, TimeoutError))


def download_to_path(s3_key: str, local_path: Path) -> Path:
    """
    Download S3 object to local_path.

    Writes directly to the destination (no boto3 download_file rename).
    On Windows, if the target is locked, fall back to a unique sibling name.
    """
    from botocore.exceptions import ClientError

    if is_local_object_key(s3_key):
        import shutil

        src = local_object_path(s3_key)
        if not src.is_file():
            raise FileNotFoundError(f"Local output not found: {src}")
        local_path = Path(local_path)
        local_path = local_path.with_name(shorten_local_filename(local_path.name))
        local_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, local_path)
        return local_path

    local_path = Path(local_path)
    # Enforce short final name as well (deep job paths / Windows MAX_PATH).
    local_path = local_path.with_name(shorten_local_filename(local_path.name))
    local_path.parent.mkdir(parents=True, exist_ok=True)

    destination = local_path
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        error: Exception | None = None
        try:
            return _download_bytes_to_file(s3_key, destination)
        except PermissionError:
            if destination != local_path:
                raise
            # Destination locked (Windows) — write beside it under a unique name.
            destination = _unique_sibling(local_path)
            continue
        except ClientError as exc:
            code = str((exc.response or {}).get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise FileNotFoundError(f"S3 object not found: {s3_key!r}") from exc
            error = exc
            retryable = _is_retryable_download_error(exc)
        except Exception as exc:  # network stream errors can vary by urllib3 version
            error = exc
            retryable = _is_retryable_download_error(exc)

        # Exception targets are cleared when their except block exits. Keep a
        # separate reference for retry logging and the final re-raise.
        assert error is not None
        if not retryable or attempt == max_attempts:
            logger.error(
                "S3 download failed for %s after %s attempt(s)",
                s3_key,
                attempt,
                exc_info=(type(error), error, error.__traceback__),
            )
            raise error.with_traceback(error.__traceback__)

        # Remove a partial transfer before restarting from byte zero.
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not clear partial S3 download %s", destination)
        delay = min(2 ** (attempt - 1), 15)
        logger.warning(
            "S3 download attempt %s/%s failed for %s (%s: %s); retrying in %ss",
            attempt,
            max_attempts,
            s3_key,
            type(error).__name__,
            error,
            delay,
        )
        time.sleep(delay)


def delete_object(s3_key: str) -> None:
    if is_local_object_key(s3_key):
        path = local_object_path(s3_key)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove local output %s", path)
        return
    client = s3_client()
    client.delete_object(Bucket=bucket_name(), Key=s3_key)


def delete_keys(keys: list[str]) -> None:
    if not keys:
        return
    remote: list[str] = []
    for key in keys:
        if is_local_object_key(key):
            delete_object(key)
        elif key:
            remote.append(key)
    if not remote:
        return
    client = s3_client()
    bucket = bucket_name()
    # delete_objects accepts up to 1000 keys
    for i in range(0, len(remote), 1000):
        chunk = remote[i : i + 1000]
        client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
        )
