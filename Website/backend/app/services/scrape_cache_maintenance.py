"""Daily compaction for shared IHMCL and permit scrape-cache files."""

from __future__ import annotations

import logging
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

import pandas as pd
from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.extensions import db
from app.models.exception_job import ExceptionJob
from app.models.ihmcl_scrape_cache import IhmclScrapeCacheFile
from app.models.permit_scrape_cache_file import PermitScrapeCacheFile
from app.services.exception_job_s3 import (
    IHMCL_SCRAPE_CACHE_PREFIX,
    PERMIT_SCRAPE_CACHE_PREFIX,
    SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES,
    bucket_name,
    download_to_path,
    list_ihmcl_scrape_cache_objects,
    list_permit_scrape_cache_objects,
    s3_client,
    upload_ihmcl_scrape_cache_file,
    upload_permit_scrape_cache_file,
)

logger = logging.getLogger(__name__)

# Shared with cache readers so they cannot list a source and then lose it while
# it is being compacted and deleted from S3.
SCRAPE_CACHE_MAINTENANCE_LOCK_KEY = 724193805119
_MAX_GROUP_SOURCE_BYTES = 32 * 1024 * 1024


@contextmanager
def shared_scrape_cache_lock(*, wait: bool = True) -> Iterator[bool]:
    """Coordinate cache readers and compaction across all backend processes."""
    connection = acquire_shared_scrape_cache_lock(wait=wait)
    try:
        yield connection is not None
    finally:
        if connection is not None:
            release_shared_scrape_cache_lock(connection)


def acquire_shared_scrape_cache_lock(*, wait: bool = True):
    connection = db.engine.connect()
    sql = (
        "SELECT pg_advisory_lock(CAST(:lock_key AS BIGINT))"
        if wait
        else "SELECT pg_try_advisory_lock(CAST(:lock_key AS BIGINT))"
    )
    try:
        acquired = connection.execute(
            text(sql), {"lock_key": SCRAPE_CACHE_MAINTENANCE_LOCK_KEY}
        ).scalar()
        if wait or bool(acquired):
            return connection
    except Exception:
        connection.close()
        raise
    connection.close()
    return None


def release_shared_scrape_cache_lock(connection) -> None:
    try:
        connection.execute(
            text("SELECT pg_advisory_unlock(CAST(:lock_key AS BIGINT))"),
            {"lock_key": SCRAPE_CACHE_MAINTENANCE_LOCK_KEY},
        )
        connection.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Could not release scrape-cache maintenance lock")
    finally:
        connection.close()


def _source_groups(rows: list, *, threshold: int) -> list[list]:
    groups: list[list] = []
    current: list = []
    total = 0
    for row in rows:
        size = int(row.file_size_bytes or 0)
        if size <= 0 or size >= threshold:
            continue
        if current and total + size > _MAX_GROUP_SOURCE_BYTES:
            groups.append(current)
            current = []
            total = 0
        current.append(row)
        total += size
    if current:
        groups.append(current)
    return groups


def _read_header(path: Path) -> list[str]:
    if path.suffix.lower() == ".csv":
        frame = pd.read_csv(
            path,
            nrows=0,
            dtype=object,
            keep_default_na=False,
            encoding="utf-8-sig",
        )
    else:
        frame = pd.read_excel(path, sheet_name=0, nrows=0, dtype=object)
    return [str(column) for column in frame.columns]


def _write_aggregate_csv(paths: list[Path], output_path: Path) -> int:
    headers: list[str] = []
    for path in paths:
        for column in _read_header(path):
            if column not in headers:
                headers.append(column)
    if not headers:
        return 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    first = True
    for path in paths:
        if path.suffix.lower() == ".csv":
            frames = pd.read_csv(
                path,
                dtype=object,
                keep_default_na=False,
                encoding="utf-8-sig",
                chunksize=100_000,
            )
        else:
            frames = [pd.read_excel(path, sheet_name=0, dtype=object)]
        for frame in frames:
            frame.columns = [str(column) for column in frame.columns]
            aligned = frame.reindex(columns=headers)
            aligned.to_csv(
                output_path,
                mode="w" if first else "a",
                index=False,
                header=first,
                encoding="utf-8-sig" if first else "utf-8",
                lineterminator="\n",
            )
            rows_written += len(aligned)
            first = False
    return rows_written


def _track_aggregate(model, stored: dict, filename: str) -> None:
    row = {
        "source_job_uuid": None,
        "original_file_name": filename,
        "s3_key": stored["s3_key"],
        "file_size_bytes": stored.get("file_size_bytes"),
        "created_at": datetime.now(timezone.utc),
    }
    statement = pg_insert(model).values(**row).on_conflict_do_nothing(
        index_elements=[model.s3_key]
    )
    db.session.execute(statement)
    db.session.commit()


def _delete_sources(model, rows: list) -> None:
    keys = [str(row.s3_key) for row in rows if row.s3_key]
    if not keys:
        return
    client = s3_client()
    deleted_keys: list[str] = []
    errors: list[dict] = []
    for offset in range(0, len(keys), 1000):
        chunk = keys[offset : offset + 1000]
        response = client.delete_objects(
            Bucket=bucket_name(),
            Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": False},
        )
        deleted_keys.extend(
            str(item.get("Key"))
            for item in (response.get("Deleted") or [])
            if item.get("Key")
        )
        errors.extend(response.get("Errors") or [])
    removed_ids = [row.id for row in rows if str(row.s3_key) in set(deleted_keys)]
    if removed_ids:
        db.session.query(model).filter(model.id.in_(removed_ids)).delete(
            synchronize_session=False
        )
        db.session.commit()
    if errors:
        raise RuntimeError(
            "S3 could not delete every source cache object after aggregation: "
            f"{errors[:5]}"
        )
    # S3 returns an entry for every successful delete when Quiet=False.
    if len(deleted_keys) != len(keys):
        raise RuntimeError(
            f"S3 confirmed deletion of {len(deleted_keys)} of {len(keys)} source cache objects."
        )


def _compact_kind(
    *,
    kind: str,
    model,
    objects: list[dict],
    should_defer: Callable[[], bool],
) -> tuple[int, int, bool]:
    prefix = IHMCL_SCRAPE_CACHE_PREFIX if kind == "ihmcl" else PERMIT_SCRAPE_CACHE_PREFIX
    # Backfill S3 sizes into the file index before selecting files for compaction.
    values = []
    for item in objects:
        key = str(item.get("Key") or "").strip()
        if not key:
            continue
        modified = item.get("LastModified") or datetime.now(timezone.utc)
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=timezone.utc)
        values.append(
            {
                "source_job_uuid": None,
                "original_file_name": Path(key).name,
                "s3_key": key,
                "file_size_bytes": item.get("Size"),
                "created_at": modified,
            }
        )
    if values:
        insert = pg_insert(model).values(values)
        db.session.execute(
            insert.on_conflict_do_update(
                index_elements=[model.s3_key],
                set_={
                    "file_size_bytes": func.coalesce(
                        model.file_size_bytes,
                        insert.excluded.file_size_bytes,
                    )
                },
            )
        )
        db.session.commit()

    rows = (
        model.query.filter(model.file_size_bytes < SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES)
        .order_by(model.created_at.asc(), model.id.asc())
        .all()
    )
    rows = [
        row
        for row in rows
        if Path(row.original_file_name or row.s3_key).suffix.lower()
        in {".xlsx", ".xlsm", ".xls", ".csv"}
    ]
    groups = _source_groups(rows, threshold=SCRAPE_CACHE_AGGREGATE_THRESHOLD_BYTES)
    aggregate_count = 0
    source_count = 0
    logger.info(
        "%s cache compaction found %s file(s) below 10 MiB in %s group(s)",
        kind.upper(),
        sum(len(group) for group in groups),
        len(groups),
    )
    if not groups:
        return aggregate_count, source_count, False

    with tempfile.TemporaryDirectory(prefix=f"{kind}_cache_compact_") as temp:
        temp_root = Path(temp)
        for group_index, group in enumerate(groups, start=1):
            if should_defer():
                logger.info(
                    "Yielding scrape-cache maintenance to queued/running E05/E06 job(s) "
                    "before %s group %s/%s",
                    kind.upper(),
                    group_index,
                    len(groups),
                )
                return aggregate_count, source_count, True
            logger.info(
                "Compacting %s cache group %s/%s (%s source file(s))",
                kind.upper(),
                group_index,
                len(groups),
                len(group),
            )
            paths: list[Path] = []
            for index, row in enumerate(group, start=1):
                suffix = Path(row.original_file_name or row.s3_key).suffix.lower()
                if suffix not in {".xlsx", ".xlsm", ".xls", ".csv"}:
                    logger.warning(
                        "Leaving unsupported %s cache object for later: %s",
                        kind,
                        row.s3_key,
                    )
                    continue
                target = temp_root / f"{group_index:04d}_{index:06d}{suffix}"
                download_to_path(row.s3_key, target)
                paths.append(target)
            if not paths:
                continue

            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            output_name = (
                f"{stamp}_ihmcl_scrape_aggregate.csv"
                if kind == "ihmcl"
                else f"{stamp}_permit_scrape_aggregate.csv"
            )
            output_path = temp_root / output_name
            row_count = _write_aggregate_csv(paths, output_path)
            if row_count == 0:
                logger.warning(
                    "Not replacing %s cache inputs in group %s because they had no data rows",
                    kind,
                    group_index,
                )
                continue

            upload = (
                upload_ihmcl_scrape_cache_file
                if kind == "ihmcl"
                else upload_permit_scrape_cache_file
            )
            stored = upload(file_path=output_path, original_file_name=output_name)
            _track_aggregate(model, stored, output_name)
            # Delete inputs only after the aggregate is in S3 and indexed.
            _delete_sources(model, group)
            aggregate_count += 1
            source_count += len(group)
            logger.info(
                "Compacted %s scrape cache group %s: %s source file(s), "
                "%s row(s), aggregate size=%s bytes, key=%s",
                kind,
                group_index,
                len(group),
                row_count,
                stored.get("file_size_bytes"),
                stored.get("s3_key"),
            )
    return aggregate_count, source_count, False


def run_daily_scrape_cache_maintenance() -> bool:
    """Compact small shared cache files once while holding the global lock."""
    with shared_scrape_cache_lock(wait=False) as acquired:
        if not acquired:
            logger.info("Scrape-cache maintenance skipped; cache is being read elsewhere")
            return False
        def has_active_or_queued_scrapes() -> bool:
            return (
                ExceptionJob.query.filter(
                    ExceptionJob.status.in_(["queued", "running"]),
                    func.lower(ExceptionJob.program_code).in_(
                        ["e05", "e05_group", "e06"]
                    ),
                )
                .limit(1)
                .first()
                is not None
            )

        active_scrapes = ExceptionJob.query.filter(
            ExceptionJob.status.in_(["queued", "running"]),
            func.lower(ExceptionJob.program_code).in_(["e05", "e05_group", "e06"]),
        ).count()
        if active_scrapes:
            logger.info(
                "Scrape-cache maintenance deferred; %s E05/E06 job(s) are queued or running",
                active_scrapes,
            )
            return False
        results: dict[str, tuple[int, int] | None] = {}
        for kind, model, list_objects in (
            ("ihmcl", IhmclScrapeCacheFile, list_ihmcl_scrape_cache_objects),
            ("permit", PermitScrapeCacheFile, list_permit_scrape_cache_objects),
        ):
            try:
                result = _compact_kind(
                    kind=kind,
                    model=model,
                    objects=list_objects(retention_days=3650),
                    should_defer=has_active_or_queued_scrapes,
                )
                results[kind] = result[:2]
                if result[2]:
                    return False
            except Exception:  # noqa: BLE001 - one cache must not block the other
                results[kind] = None
                db.session.rollback()
                logger.exception("Daily %s scrape-cache compaction failed", kind)
        logger.info(
            "Daily scrape-cache compaction finished: IHMCL=%s; permit=%s",
            results.get("ihmcl"),
            results.get("permit"),
        )
        return True
