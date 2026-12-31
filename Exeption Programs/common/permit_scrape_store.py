"""Shared E6 permit scrape rows in Toll_Analytics_DB.

Not plaza-specific. A vehicle saved here is reused for every plaza.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

PERMIT_TYPE = "Permit Type"
PERMIT_NO = "Permit/Authorization No"
PERMIT_VALIDITY = "Permit Validity"
VEHICLE_COL = "Veh Reg No"
PERMIT_CACHE_RETENTION_DAYS = 180
_USEFUL_SKIP = {"", "none", "nan", "null", "na", "nat", "-"}
_INSERT_CHUNK = 500
_UPSERT_ATTEMPTS = 5


def _load_dotenv_files() -> None:
    from common.mapping_store import _load_dotenv_files as load_env

    load_env()


def _connect():
    from common.mapping_store import _connect as connect

    return connect()


def _useful(value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.casefold() in _USEFUL_SKIP:
        return ""
    return text


def _normalize_vehicle(value) -> str:
    if value is None:
        return ""
    text = str(value).strip().upper()
    if text.casefold() in _USEFUL_SKIP:
        return ""
    return re.sub(r"[^A-Z0-9]", "", text)


def rows_from_frame(frame, vehicle_col: str) -> list[tuple]:
    """Useful permit rows only. Failures stored as 'none' are left out."""
    if frame is None or getattr(frame, "empty", True):
        return []
    if vehicle_col not in frame.columns:
        return []
    now = datetime.now(timezone.utc)
    out: list[tuple] = []
    seen: set[str] = set()
    type_col = PERMIT_TYPE if PERMIT_TYPE in frame.columns else None
    no_col = PERMIT_NO if PERMIT_NO in frame.columns else None
    validity_col = PERMIT_VALIDITY if PERMIT_VALIDITY in frame.columns else None
    types = frame[type_col].tolist() if type_col else [""] * len(frame)
    numbers = frame[no_col].tolist() if no_col else [""] * len(frame)
    validities = frame[validity_col].tolist() if validity_col else [""] * len(frame)
    for vehicle_raw, permit_type, permit_no, validity in zip(
        frame[vehicle_col].tolist(), types, numbers, validities
    ):
        vehicle = _normalize_vehicle(vehicle_raw)
        if not vehicle or vehicle in seen:
            continue
        permit_type = _useful(permit_type)
        permit_no = _useful(permit_no)
        validity = _useful(validity)
        if not (permit_type or permit_no or validity):
            continue
        seen.add(vehicle)
        out.append((vehicle, permit_type, permit_no, validity, now))
    return out


def upsert_permit_rows(rows: list[tuple]) -> int:
    """Insert or replace permit rows. Returns how many were written."""
    if not rows:
        return 0
    _load_dotenv_files()
    import psycopg2
    from psycopg2.extras import execute_values

    sql = """
        INSERT INTO permit_scrape_cache (
            vehicle_reg_no,
            permit_type,
            permit_authorization_no,
            permit_validity,
            scraped_at
        ) VALUES %s
        ON CONFLICT (vehicle_reg_no) DO UPDATE SET
            permit_type = COALESCE(
                NULLIF(EXCLUDED.permit_type, ''), permit_scrape_cache.permit_type
            ),
            permit_authorization_no = COALESCE(
                NULLIF(EXCLUDED.permit_authorization_no, ''),
                permit_scrape_cache.permit_authorization_no
            ),
            permit_validity = COALESCE(
                NULLIF(EXCLUDED.permit_validity, ''), permit_scrape_cache.permit_validity
            ),
            scraped_at = EXCLUDED.scraped_at
    """
    last_error: Exception | None = None
    for attempt in range(1, _UPSERT_ATTEMPTS + 1):
        written = 0
        conn = None
        try:
            conn = _connect()
            with conn.cursor() as cur:
                for start in range(0, len(rows), _INSERT_CHUNK):
                    chunk = rows[start : start + _INSERT_CHUNK]
                    execute_values(cur, sql, chunk)
                    written += len(chunk)
            conn.commit()
            return written
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            last_error = exc
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if attempt < _UPSERT_ATTEMPTS:
                delay = min(2 ** (attempt - 1), 8)
                print(
                    f"WARNING permit cache DB write attempt {attempt}/"
                    f"{_UPSERT_ATTEMPTS} failed; retrying in {delay}s: {exc}",
                    flush=True,
                )
                time.sleep(delay)
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise RuntimeError(
        f"Permit cache DB write failed after {_UPSERT_ATTEMPTS} attempts: "
        f"{last_error}"
    ) from last_error


def upsert_permit_frame(frame, vehicle_col: str) -> int:
    rows = rows_from_frame(frame, vehicle_col)
    if not rows:
        return 0
    count = upsert_permit_rows(rows)
    if count:
        print(f"Saved {count:,} permit row(s) to the shared database.", flush=True)
    return count


def fetch_cached_permits(
    vehicle_keys: set[str],
    *,
    vehicle_col: str,
    retention_days: int = PERMIT_CACHE_RETENTION_DAYS,
):
    """Return recent stored permits for these vehicles."""
    import pandas as pd

    keys = [key for key in vehicle_keys if key]
    if not keys:
        return pd.DataFrame(columns=[vehicle_col, PERMIT_TYPE, PERMIT_NO, PERMIT_VALIDITY])
    cutoff = datetime.now(timezone.utc) - timedelta(
        days=max(1, int(retention_days))
    )
    _load_dotenv_files()
    frames = []
    conn = _connect()
    try:
        with conn.cursor() as cur:
            for start in range(0, len(keys), _INSERT_CHUNK):
                chunk = keys[start : start + _INSERT_CHUNK]
                cur.execute(
                    """
                    SELECT vehicle_reg_no, permit_type,
                           permit_authorization_no, permit_validity
                    FROM permit_scrape_cache
                    WHERE vehicle_reg_no = ANY(%s)
                      AND scraped_at >= %s
                    """,
                    (chunk, cutoff),
                )
                frames.extend(cur.fetchall())
    finally:
        conn.close()
    if not frames:
        return pd.DataFrame(columns=[vehicle_col, PERMIT_TYPE, PERMIT_NO, PERMIT_VALIDITY])
    out = pd.DataFrame(
        frames,
        columns=[vehicle_col, PERMIT_TYPE, PERMIT_NO, PERMIT_VALIDITY],
    )
    return out


def cached_vehicle_keys(
    vehicle_keys: set[str],
    *,
    retention_days: int = PERMIT_CACHE_RETENTION_DAYS,
) -> set[str]:
    """Vehicles with a recent stored permit row."""
    keys = [key for key in vehicle_keys if key]
    if not keys:
        return set()
    cutoff = datetime.now(timezone.utc) - timedelta(
        days=max(1, int(retention_days))
    )
    _load_dotenv_files()
    found: set[str] = set()
    conn = _connect()
    try:
        with conn.cursor() as cur:
            for start in range(0, len(keys), _INSERT_CHUNK):
                chunk = keys[start : start + _INSERT_CHUNK]
                cur.execute(
                    """
                    SELECT vehicle_reg_no
                    FROM permit_scrape_cache
                    WHERE vehicle_reg_no = ANY(%s)
                      AND scraped_at >= %s
                    """,
                    (chunk, cutoff),
                )
                found.update(row[0] for row in cur.fetchall() if row and row[0])
    finally:
        conn.close()
    return found


def cleanup_expired_permits(
    *, retention_days: int = PERMIT_CACHE_RETENTION_DAYS
) -> int:
    """Delete permit rows older than the shared cache retention window."""
    cutoff = datetime.now(timezone.utc) - timedelta(
        days=max(1, int(retention_days))
    )
    _load_dotenv_files()
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM permit_scrape_cache WHERE scraped_at < %s",
                (cutoff,),
            )
            deleted = max(0, int(cur.rowcount or 0))
        conn.commit()
        return deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
