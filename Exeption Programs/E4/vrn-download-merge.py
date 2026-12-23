"""
E4 — Download VRN files from submissions DB and merge Veh Reg No + TC Class.

Uses column vrn_file_url. Keywords / aliases live in vrn_merge_config.json.

  python vrn-download-merge.py
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import pandas as pd
import psycopg2
import requests
from dotenv import load_dotenv
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
WEBSITE_ENV = BASE_DIR.parent.parent / "Website" / "backend" / ".env"
CONFIG_PATH = BASE_DIR / "vrn_merge_config.json"

ENTITY_NAME = "odhaki_paipkhar"
FROM_DATE = "2026-01-01"
TO_DATE = "2026-04-30"

DOWNLOAD_FOLDER = BASE_DIR / "vrn_downloads"
MERGED_OUTPUT_DIR = BASE_DIR / "output"

DOWNLOAD_TIMEOUT_SECONDS = 180
SKIP_EXISTING = True
DOWNLOAD_ONLY = False
EXCEL_EXTENSIONS = {".xlsx", ".xls", ".xlsm", ".csv"}


def load_env() -> None:
    """Prefer process env (Docker) / Website/backend/.env; E4/.env is optional."""
    loaded_any = False
    backend_root = os.environ.get("WEBSITE_BACKEND_ROOT", "").strip()
    candidates = []
    if backend_root:
        candidates.append(Path(backend_root).expanduser() / ".env")
    candidates.extend([WEBSITE_ENV, ENV_FILE])
    for path in candidates:
        if path.is_file():
            load_dotenv(path, override=False)
            loaded_any = True
    if loaded_any:
        return
    if os.getenv("DB_HOST", "").strip() and os.getenv("DB_NAME", "").strip():
        return
    raise FileNotFoundError(
        f"Env file not found: tried {WEBSITE_ENV} and {ENV_FILE}"
    )


def require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing required env var: {name} "
            "(checked process env and Website/backend/.env)"
        )
    return value


def connection_kwargs() -> dict:
    """Submissions DB (VRN URLs) lives in Source_DB_NAME, not analytics DB_NAME."""
    database = (
        os.getenv("Source_DB_NAME", "").strip()
        or os.getenv("SOURCE_DB_NAME", "").strip()
    )
    if not database:
        raise RuntimeError(
            "Missing Source_DB_NAME (submissions DB) in Website/backend/.env. "
            "DB_NAME is the analytics database and does not contain submissions."
        )
    return {
        "host": require_env("DB_HOST"),
        "port": int(os.getenv("DB_PORT", "5432").strip() or "5432"),
        "user": require_env("DB_USER"),
        "password": os.getenv("DB_PASSWORD", ""),
        "database": database,
    }


def table_name() -> str:
    return (
        os.getenv("exceptions_Table_NAME", "").strip()
        or "submissions"
    )


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open(encoding="utf-8") as fh:
        config = json.load(fh)
    programs = BASE_DIR.parent
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.header_match import normalize_header_match
    from common.mapping_store import alias_list, overlay_shared_config

    config = overlay_shared_config(
        config, header_source="vrn", match_source="vrn_thin"
    )
    merge_columns = config.get("merge_columns") or {}
    for canonical, local_aliases in merge_columns.items():
        local_aliases = (
            local_aliases if isinstance(local_aliases, list) else [local_aliases]
        )
        aliases = alias_list("column_alias", str(canonical)) + local_aliases
        merged: list[str] = []
        seen: set[str] = set()
        for alias in aliases:
            text = str(alias)
            key = normalize_header_match(text)
            if key and key not in seen:
                merged.append(text)
                seen.add(key)
        merge_columns[canonical] = merged
    return config


_BLANK_DATE = {"", "na", "n/a", "null", "none", "nat", "nan", "-"}
_DAY_FIRST_FORMATS = (
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %I:%M:%S %p",
    "%d/%m/%Y %I:%M %p",
    "%d-%m-%Y %I:%M:%S %p",
    "%d-%m-%Y %I:%M %p",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d-%m-%Y",
    "%d/%m/%Y",
)
_MONTH_FIRST_FORMATS = (
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m-%d-%Y %I:%M:%S %p",
    "%m-%d-%Y %I:%M %p",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m-%d-%Y %H:%M:%S",
    "%m-%d-%Y %H:%M",
    "%m/%d/%Y",
    "%m-%d-%Y",
)
# 27-Apr-2026 08:01:54 AM — month name, so day/month order is not ambiguous.
_NAMED_MONTH_FORMATS = (
    "%d-%b-%Y %I:%M:%S %p",
    "%d-%b-%Y %I:%M %p",
    "%d-%b-%Y %H:%M:%S",
    "%d-%b-%Y",
)
_PLAIN_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
) + _NAMED_MONTH_FORMATS


def parse_vrn_date(value, date_order: str = "") -> datetime | None:
    text = _normalize_header_cell(value)
    if text.casefold() in _BLANK_DATE:
        return None
    order = str(date_order or "").strip().casefold()
    if order == "dd-mmm-yyyy":
        formats = _NAMED_MONTH_FORMATS + _PLAIN_FORMATS
        dayfirst = True
    elif order == "mm/dd/yyyy":
        formats = _MONTH_FIRST_FORMATS + _PLAIN_FORMATS
        dayfirst = False
    else:
        formats = _DAY_FIRST_FORMATS + _PLAIN_FORMATS
        dayfirst = True
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    parsed = pd.to_datetime(text, dayfirst=dayfirst, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.to_pydatetime()


def parse_iso_date(value: str, label: str) -> date:
    text = str(value or "").strip()
    if not text:
        raise RuntimeError(f"Set {label} (YYYY-MM-DD).")
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise RuntimeError(f"{label} must be YYYY-MM-DD, got {value!r}.") from exc


def validate_interval(from_date: str, to_date: str) -> tuple[date, date]:
    start = parse_iso_date(from_date, "FROM_DATE")
    end = parse_iso_date(to_date, "TO_DATE")
    if end < start:
        raise RuntimeError("TO_DATE must be on or after FROM_DATE.")
    return start, end


def fetch_vrn_records(conn, *, entity_name: str, start: date, end: date) -> list[dict]:
    query = sql.SQL(
        """
        SELECT id, entity_name, date, vrn_file_url
        FROM {table}
        WHERE entity_name = %s
          AND date::date >= %s
          AND date::date <= %s
          AND vrn_file_url IS NOT NULL
          AND TRIM(vrn_file_url::text) <> ''
        ORDER BY date, id
        """
    ).format(table=sql.Identifier(table_name()))
    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(query, (entity_name, start.isoformat(), end.isoformat()))
        return [dict(row) for row in cursor.fetchall()]


def filename_from_url(url: str, record_id: int) -> str:
    path = unquote(urlparse(url).path)
    name = Path(path).name
    if name:
        return name
    return f"vrn_{record_id}.xlsx"


def safe_part(value) -> str:
    text = str(value).strip() if value not in (None, "") else "unknown"
    return re.sub(r"[\\/:*?\"<>|]+", "-", text)


def build_local_path(
    output_folder: Path,
    entity_name: str,
    record_date,
    filename: str,
) -> Path:
    if hasattr(record_date, "strftime"):
        date_str = record_date.strftime("%Y-%m-%d")
    else:
        date_str = str(record_date)[:10]
    return output_folder / safe_part(entity_name) / date_str / filename


def download_file(url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, timeout=DOWNLOAD_TIMEOUT_SECONDS)
    response.raise_for_status()
    destination.write_bytes(response.content)


def download_vrn_files(
    conn,
    *,
    entity_name: str,
    start: date,
    end: date,
    output_folder: Path,
    skip_existing: bool = SKIP_EXISTING,
) -> tuple[list[Path], dict[str, int]]:
    records = fetch_vrn_records(conn, entity_name=entity_name, start=start, end=end)
    stats = {"found": len(records), "downloaded": 0, "skipped": 0, "failed": 0}
    local_paths: list[Path] = []

    print(f"Entity: {entity_name}")
    print(f"Date range: {start.isoformat()} → {end.isoformat()}")
    print(f"Table: {table_name()}")
    print(f"Download folder: {output_folder.resolve()}")
    print(f"Records with vrn_file_url: {len(records)}\n")

    for index, record in enumerate(records, start=1):
        record_id = record["id"]
        url = str(record["vrn_file_url"]).strip()
        filename = filename_from_url(url, record_id)
        local_path = build_local_path(
            output_folder, record["entity_name"], record["date"], filename
        )
        prefix = f"[{index}/{len(records)}] id={record_id} date={record['date']}"

        if skip_existing and local_path.is_file() and local_path.stat().st_size > 0:
            print(f"{prefix} SKIP (exists): {local_path}")
            stats["skipped"] += 1
            local_paths.append(local_path)
            continue

        try:
            print(f"{prefix} DOWNLOAD → {local_path}")
            download_file(url, local_path)
            stats["downloaded"] += 1
            local_paths.append(local_path)
        except requests.RequestException as exc:
            print(f"{prefix} FAILED: {exc}")
            stats["failed"] += 1

    print("\nDownload summary")
    print(f"  Found:      {stats['found']}")
    print(f"  Downloaded: {stats['downloaded']}")
    print(f"  Skipped:    {stats['skipped']}")
    print(f"  Failed:     {stats['failed']}")
    return local_paths, stats


def _normalize_header_cell(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).replace("\n", " ").replace("\r", " ").strip()
    return " ".join(text.split())


def _normalize_header_key(value) -> str:
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.header_match import normalize_header_match

    return normalize_header_match(value)


def detect_header_row(
    df_raw: pd.DataFrame,
    keywords: list[str],
    *,
    scan_rows: int,
    min_matches: int,
) -> int:
    keyword_keys = {_normalize_header_key(k) for k in keywords if str(k).strip()}
    if not keyword_keys:
        raise ValueError("header_keywords is empty in vrn_merge_config.json")

    best_idx, best_score = _best_header_candidate(df_raw, keyword_keys, scan_rows)
    if best_idx is None or best_score < int(min_matches):
        raise ValueError(
            f"Header row not detected (need >= {min_matches} keyword matches; "
            f"best score={best_score})."
        )
    return best_idx


def _best_header_candidate(
    df_raw: pd.DataFrame,
    keyword_keys: set[str],
    scan_rows: int,
) -> tuple[int | None, int]:
    limit = min(int(scan_rows), len(df_raw))
    best_idx = None
    best_score = -1
    for row_idx in range(limit):
        cells = {_normalize_header_key(v) for v in df_raw.iloc[row_idx].tolist()}
        cells.discard("")
        score = sum(1 for key in keyword_keys if key in cells)
        if score > best_score:
            best_score = score
            best_idx = row_idx
    return best_idx, best_score


def read_first_sheet_raw(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        # Skip malformed rows (extra commas in unquoted text) instead of failing
        # the whole file — e.g. "Expected 26 fields in line N, saw 27".
        try:
            return pd.read_csv(
                path,
                header=None,
                dtype=str,
                keep_default_na=False,
                on_bad_lines="warn",
            )
        except TypeError:
            # Older pandas
            return pd.read_csv(
                path,
                header=None,
                dtype=str,
                keep_default_na=False,
                error_bad_lines=False,
                warn_bad_lines=True,
            )
    return pd.read_excel(path, sheet_name=0, header=None, dtype=str)


def read_best_workbook_sheet(
    path: Path,
    *,
    keywords: list[str],
    scan_rows: int,
    min_matches: int,
    required_columns: list[str] | None = None,
) -> tuple[pd.DataFrame, int, str]:
    """Select the workbook sheet whose top rows best match the VRN header."""
    keyword_keys = {
        _normalize_header_key(keyword)
        for keyword in keywords
        if str(keyword).strip()
    }
    if not keyword_keys:
        raise ValueError("header_keywords is empty in vrn_merge_config.json")

    best: tuple[int, int, int, str, int] | None = None
    best_preview: pd.DataFrame | None = None
    best_score_seen = -1
    with pd.ExcelFile(path) as workbook:
        for sheet_index, sheet_name in enumerate(workbook.sheet_names):
            # Header selection only needs the configured top-row scan window.
            # Reading every complete sheet here made large workbooks get parsed
            # repeatedly before the selected sheet was parsed again below.
            raw = workbook.parse(
                sheet_name=sheet_name,
                header=None,
                dtype=str,
                nrows=scan_rows,
            )
            header_idx, score = _best_header_candidate(
                raw, keyword_keys, scan_rows
            )
            best_score_seen = max(best_score_seen, score)
            if header_idx is None or score < int(min_matches):
                continue
            worksheet = workbook.book[sheet_name]
            row_count = int(getattr(worksheet, "max_row", 0) or 0)
            candidate = (score, row_count, -sheet_index, sheet_name, header_idx)
            if best is None or candidate[:3] > best[:3]:
                best = candidate
                best_preview = raw
        if best is not None:
            assert best_preview is not None
            header_values = best_preview.iloc[best[4]].tolist()
            wanted_keys = {
                _normalize_header_key(value)
                for value in (required_columns or keywords)
                if str(value).strip()
            }
            usecols = [
                column_idx
                for column_idx, value in enumerate(header_values)
                if _normalize_header_key(value) in wanted_keys
            ]
            if not usecols:
                usecols = [
                    column_idx
                    for column_idx, value in enumerate(header_values)
                    if _normalize_header_key(value) in keyword_keys
                ]
            raw = workbook.parse(
                sheet_name=best[3],
                header=None,
                dtype=str,
                usecols=usecols,
            )

    if best is None:
        raise ValueError(
            f"Header row not detected in any worksheet (need >= {min_matches} "
            f"keyword matches; best score={best_score_seen})."
        )
    score, _row_count, _sheet_order, sheet_name, header_idx = best
    print(
        f"  Selected worksheet {sheet_name!r} "
        f"(header row {header_idx + 1}, score={score})"
    )
    return raw, header_idx, sheet_name


def dataframe_from_header(
    df_raw: pd.DataFrame, header_idx: int
) -> tuple[list[str], pd.DataFrame]:
    headers = [_normalize_header_cell(v) for v in df_raw.iloc[header_idx].tolist()]
    while headers and headers[-1] == "":
        headers.pop()
    if not any(headers):
        raise ValueError("Detected header row is empty")
    body = df_raw.iloc[header_idx + 1 :, : len(headers)].copy()
    body.columns = headers
    body = body.dropna(how="all").reset_index(drop=True)
    return headers, body


def resolve_column(headers: list[str], aliases: list[str]) -> str | None:
    by_key = {_normalize_header_key(h): h for h in headers if _normalize_header_cell(h)}
    for alias in aliases or []:
        key = _normalize_header_key(alias)
        if key and key in by_key:
            return by_key[key]
    return None


def _format_date_values(values: pd.Series, canonical: str, date_order: str) -> list[str]:
    texts = values.astype(str).tolist()
    if "date" not in canonical.casefold():
        return texts
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import infer_day_first

    detected = infer_day_first(texts)
    order = date_order
    if detected is True:
        order = "dd/mm/yyyy"
    elif detected is False:
        order = "mm/dd/yyyy"
    parsed = [parse_vrn_date(value, order) for value in texts]
    return [
        stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp is not None else ""
        for stamp in parsed
    ]


def _resolve_datetime_columns(
    df: pd.DataFrame,
    headers: list[str],
    merge_columns: dict[str, list[str]],
    date_order: str,
) -> tuple[dict[str, list[str] | pd.Series], list[str]]:
    """
    Prefer a single date-time column (read_datetime).
    If absent, fall back to separate DATE + TIME and combine into read_datetime.
    """
    result: dict[str, list[str] | pd.Series] = {}
    missing: list[str] = []

    wants_dt = "read_datetime" in merge_columns
    wants_date = "date_part" in merge_columns
    wants_time = "time_part" in merge_columns
    if not (wants_dt or wants_date or wants_time):
        return result, missing

    dt_aliases = list(merge_columns.get("read_datetime") or [])
    date_aliases = list(merge_columns.get("date_part") or [])
    time_aliases = list(merge_columns.get("time_part") or [])

    dt_source = resolve_column(headers, [str(a) for a in dt_aliases]) if dt_aliases else None
    date_source = (
        resolve_column(headers, [str(a) for a in date_aliases]) if date_aliases else None
    )
    time_source = (
        resolve_column(headers, [str(a) for a in time_aliases]) if time_aliases else None
    )

    if dt_source is not None:
        values = _format_date_values(df[dt_source], "read_datetime", date_order)
        if wants_dt:
            result["read_datetime"] = values
            print(f"  read_datetime <- {dt_source!r}")
        # Split columns stay blank when a combined datetime column is used.
        if wants_date:
            result["date_part"] = [""] * len(df)
        if wants_time:
            result["time_part"] = [""] * len(df)
        return result, missing

    if date_source is not None and time_source is not None:
        date_vals = df[date_source].astype(str)
        time_vals = df[time_source].astype(str)
        if wants_date:
            result["date_part"] = date_vals
            print(f"  date_part <- {date_source!r}")
        if wants_time:
            result["time_part"] = time_vals
            print(f"  time_part <- {time_source!r}")
        if wants_dt:
            combined = (
                date_vals.astype(str).str.strip()
                + " "
                + time_vals.astype(str).str.strip()
            ).str.strip()
            result["read_datetime"] = _format_date_values(
                combined, "read_datetime", date_order
            )
            print(
                f"  read_datetime <- {date_source!r} + {time_source!r} "
                "(fallback from separate DATE/TIME)"
            )
        return result, missing

    # Neither combined datetime nor a full DATE+TIME pair.
    if wants_dt:
        missing.append("read_datetime")
        result["read_datetime"] = [""] * len(df)
    if wants_date:
        if date_source is None:
            missing.append("date_part")
            result["date_part"] = [""] * len(df)
        else:
            result["date_part"] = df[date_source].astype(str)
            print(f"  date_part <- {date_source!r}")
    if wants_time:
        if time_source is None:
            missing.append("time_part")
            result["time_part"] = [""] * len(df)
        else:
            result["time_part"] = df[time_source].astype(str)
            print(f"  time_part <- {time_source!r}")
    if wants_dt and (date_source is None or time_source is None):
        print(
            "  WARNING: no combined date-time column; "
            "DATE+TIME fallback incomplete — read_datetime left blank"
        )
    return result, missing


def extract_merge_frame(
    path: Path,
    *,
    keywords: list[str],
    scan_rows: int,
    min_matches: int,
    merge_columns: dict[str, list[str]],
    date_order: str = "",
) -> pd.DataFrame:
    print(f"Reading: {path}")
    if path.suffix.lower() != ".csv":
        df_raw, header_idx, sheet_name = read_best_workbook_sheet(
            path,
            keywords=keywords,
            scan_rows=scan_rows,
            min_matches=min_matches,
            required_columns=[
                str(alias)
                for aliases in merge_columns.values()
                for alias in (aliases if isinstance(aliases, list) else [aliases])
            ],
        )
        print(f"  Workbook sheet selected: {sheet_name}")
    else:
        df_raw = read_first_sheet_raw(path)
        if df_raw.empty:
            raise ValueError(f"File is empty: {path.name}")
        header_idx = detect_header_row(
            df_raw, keywords, scan_rows=scan_rows, min_matches=min_matches
        )
    headers, df = dataframe_from_header(df_raw, header_idx)
    print(f"  Header at row {header_idx + 1} ({len(headers)} cols, {len(df)} rows)")

    out = pd.DataFrame(index=df.index)
    missing: list[str] = []
    datetime_keys = {"read_datetime", "date_part", "time_part"}

    for canonical, aliases in merge_columns.items():
        if str(canonical).strip().casefold() in datetime_keys:
            continue
        alias_list = aliases if isinstance(aliases, list) else [aliases]
        source = resolve_column(headers, [str(a) for a in alias_list])
        if source is None:
            missing.append(canonical)
            out[canonical] = ""
        else:
            values = _format_date_values(df[source], str(canonical), date_order)
            out[canonical] = values
            print(f"  {canonical} <- {source!r}")

    dt_values, dt_missing = _resolve_datetime_columns(
        df, headers, merge_columns, date_order
    )
    for key, values in dt_values.items():
        out[key] = values
    missing.extend(dt_missing)

    if missing:
        print(f"  WARNING missing columns (left blank): {', '.join(missing)}")
    return out


def list_local_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        p
        for p in folder.rglob("*")
        if p.is_file()
        and p.suffix.lower() in EXCEL_EXTENSIONS
        and not p.name.startswith("~$")
    )


def merge_vrn_files(
    paths: list[Path],
    config: dict,
    output_path: Path,
    date_order: str = "",
    *,
    strict: bool = False,
) -> Path:
    merge_columns = config.get("merge_columns") or {}
    keywords = list(config.get("header_keywords") or [])
    for aliases in merge_columns.values():
        keywords.extend(aliases if isinstance(aliases, list) else [aliases])
    scan_rows = int(config.get("header_scan_rows") or 25)
    min_matches = int(config.get("min_header_matches") or 2)
    if not paths:
        raise FileNotFoundError("No VRN files to merge.")

    print("\n" + "=" * 60)
    print(f"Merging {len(paths)} VRN file(s)…")
    frames: list[pd.DataFrame] = []
    errors: list[str] = []

    for path in paths:
        try:
            frames.append(
                extract_merge_frame(
                    path,
                    keywords=keywords,
                    scan_rows=scan_rows,
                    min_matches=min_matches,
                    merge_columns=merge_columns,
                    date_order=date_order,
                )
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"{path}: {exc}"
            print(f"  ERROR {msg}")
            errors.append(msg)

    if not frames:
        raise RuntimeError("No VRN files could be parsed.\n" + "\n".join(errors))
    if strict and errors:
        raise RuntimeError(
            "Some uploaded VRN files could not be merged; refusing partial E4 input:\n"
            + "\n".join(errors)
        )

    merged = pd.concat(frames, ignore_index=True)
    data_cols = [c for c in merge_columns.keys() if c in merged.columns]
    if data_cols:
        blank = merged[data_cols].apply(
            lambda col: col.astype(str).str.strip().eq("") | col.isna()
        )
        merged = merged.loc[~blank.all(axis=1)].reset_index(drop=True)

    output_path = Path(output_path)
    if not output_path.is_absolute():
        output_path = BASE_DIR / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.suffix.lower() != ".csv":
        output_path = output_path.with_suffix(".csv")
    merged.to_csv(output_path, index=False, encoding="utf-8-sig")

    print("=" * 60)
    print(f"Merged rows: {len(merged)} from {len(frames)} file(s)")
    if errors:
        print(f"Skipped / failed files: {len(errors)}")
    print(f"Wrote: {output_path}")
    return output_path


def delete_downloaded_files(paths: list[Path], download_folder: Path) -> int:
    deleted = 0
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
                deleted += 1
        except OSError as exc:
            print(f"WARNING could not delete {path}: {exc}")

    root = download_folder.resolve()
    if root.is_dir():
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
            folder = Path(dirpath)
            if folder == root:
                continue
            try:
                if not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                pass

    print(f"Deleted {deleted} downloaded VRN file(s).")
    return deleted


def run_vrn_download_merge(
    entity_name: str,
    from_date: str,
    to_date: str,
    *,
    download_folder: Path | None = None,
    merged_output_dir: Path | None = None,
    skip_existing: bool = SKIP_EXISTING,
    download_only: bool = DOWNLOAD_ONLY,
    delete_downloads: bool = True,
) -> Path | None:
    name = str(entity_name or "").strip()
    if not name:
        raise RuntimeError("entity_name is required")

    start, end = validate_interval(from_date, to_date)
    out_download = Path(download_folder or DOWNLOAD_FOLDER)
    if not out_download.is_absolute():
        out_download = BASE_DIR / out_download
    out_download.mkdir(parents=True, exist_ok=True)

    load_env()
    config = load_config()
    date_order = ""
    print(f"VRN date order for {name}: auto-detected from date values")

    print("Connecting to DB for VRN…")
    with psycopg2.connect(**connection_kwargs()) as conn:
        local_paths, _stats = download_vrn_files(
            conn,
            entity_name=name,
            start=start,
            end=end,
            output_folder=out_download,
            skip_existing=skip_existing,
        )

    if download_only:
        print("\nDOWNLOAD_ONLY=True — VRN merge skipped.")
        return None

    paths = local_paths or list_local_files(out_download / safe_part(name))
    if not paths:
        paths = list_local_files(out_download)
    if not paths:
        raise FileNotFoundError(
            f"No VRN files downloaded for entity={name!r} "
            f"range {start.isoformat()} → {end.isoformat()}"
        )

    merged_name = (
        f"{safe_part(name)}_{start.isoformat()}_{end.isoformat()}_merged_vrn.csv"
    )
    output_dir = Path(merged_output_dir or MERGED_OUTPUT_DIR)
    if not output_dir.is_absolute():
        output_dir = BASE_DIR / output_dir
    merged_path = merge_vrn_files(paths, config, output_dir / merged_name, date_order)
    if delete_downloads:
        delete_downloaded_files(paths, out_download)
    else:
        print(f"Keeping {len(paths)} downloaded VRN file(s) in {out_download}")
    return merged_path


def main() -> int:
    run_vrn_download_merge(ENTITY_NAME, FROM_DATE, TO_DATE)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"\nERROR: {exc}")
        sys.exit(1)
