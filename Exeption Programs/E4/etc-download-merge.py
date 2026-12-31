"""
E4 — Download ETC files from submissions DB and merge selected columns.

1. Read DB settings from .env in this folder.
2. Query rows for ENTITY_NAME + date interval; URL column = etc_file_url.
3. Download each file into DOWNLOAD_FOLDER.
4. Detect header via keywords in etc_merge_config.json.
5. Map alternate column names → canonical merge columns and concat.
6. After a successful merge write, delete the downloaded ETC files.

Edit runtime inputs below, then:
  python etc-download-merge.py
"""

from __future__ import annotations

import csv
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
CONFIG_PATH = BASE_DIR / "etc_merge_config.json"

# --- Runtime inputs (edit these; not in JSON) ---
ENTITY_NAME = "odhaki_paipkhar"
FROM_DATE = "2026-01-01"  # inclusive YYYY-MM-DD
TO_DATE = "2026-04-30"  # inclusive YYYY-MM-DD

DOWNLOAD_FOLDER = BASE_DIR / "etc_downloads"
# Built at run time as: {entity_name}_{FROM_DATE}_{TO_DATE}_merged_etc.csv
MERGED_OUTPUT_DIR = BASE_DIR / "output"

DOWNLOAD_TIMEOUT_SECONDS = 180
SKIP_EXISTING = True
# If True: only download, skip merge step.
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
    """Submissions DB (ETC URLs) lives in Source_DB_NAME, not analytics DB_NAME."""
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
    from common.mapping_store import overlay_shared_config

    return overlay_shared_config(config, header_source="etc")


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


def fetch_etc_records(
    conn,
    *,
    entity_name: str,
    start: date,
    end: date,
    ) -> list[dict]:
    query = sql.SQL(
        """
        SELECT
            id,
            entity_name,
            date,
            etc_file_url
        FROM {table}
        WHERE entity_name = %s
          AND date::date >= %s
          AND date::date <= %s
          AND etc_file_url IS NOT NULL
          AND TRIM(etc_file_url::text) <> ''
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
    return f"etc_{record_id}.xlsx"


def safe_part(value) -> str:
    text = str(value).strip() if value not in (None, "") else "unknown"
    return re.sub(r"[\\/:*?\"<>|]+", "-", text)


def build_local_path(
    output_folder: Path,
    entity_name: str,
    record_date,
    shift,
    filename: str,
    ) -> Path:
    if hasattr(record_date, "strftime"):
        date_str = record_date.strftime("%Y-%m-%d")
    else:
        date_str = str(record_date)[:10]
    return (
        output_folder
        / safe_part(entity_name)
        / date_str
        / safe_part(shift if shift not in (None, "") else "unknown_shift")
        / filename
    )


def download_file(url: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    response = requests.get(url, timeout=DOWNLOAD_TIMEOUT_SECONDS)
    response.raise_for_status()
    destination.write_bytes(response.content)


def download_etc_files(
    conn,
    *,
    entity_name: str,
    start: date,
    end: date,
    output_folder: Path,
    skip_existing: bool = SKIP_EXISTING,
    ) -> tuple[list[Path], dict[str, int]]:
    records = fetch_etc_records(
        conn,
        entity_name=entity_name,
        start=start,
        end=end,
    )
    stats = {"found": len(records), "downloaded": 0, "skipped": 0, "failed": 0}
    local_paths: list[Path] = []

    print(f"Entity: {entity_name}")
    print(f"Date range: {start.isoformat()} → {end.isoformat()}")
    print(f"Table: {table_name()}")
    print(f"Download folder: {output_folder.resolve()}")
    print(f"Records with etc_file_url: {len(records)}\n")

    if not records:
        print("No ETC files found for the given filters.")
        return local_paths, stats

    for index, record in enumerate(records, start=1):
        record_id = record["id"]
        url = str(record["etc_file_url"]).strip()
        filename = filename_from_url(url, record_id)
        local_path = build_local_path(
            output_folder,
            record["entity_name"],
            record["date"],
            record.get("shift") or "day",
            filename,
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
        raise ValueError("header_keywords is empty in etc_merge_config.json")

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
        # Parse with csv.reader instead of pandas' on_bad_lines="warn" so that
        # extra-width CSV rows are retained. dataframe_from_header() will align
        # body rows to the detected header width and ignore only the surplus
        # trailing field.
        encodings = ("utf-8-sig", "utf-8", "cp1252")
        last_error: UnicodeDecodeError | OSError | None = None
        for encoding in encodings:
            try:
                with path.open("r", encoding=encoding, newline="") as fh:
                    sample = fh.read(65536)
                    fh.seek(0)
                    try:
                        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
                    except csv.Error:
                        dialect = csv.excel

                    rows = list(csv.reader(fh, dialect=dialect))
                if not rows:
                    return pd.DataFrame()

                max_cols = max((len(row) for row in rows), default=0)
                if max_cols == 0:
                    return pd.DataFrame()

                padded = [row + [""] * (max_cols - len(row)) for row in rows]
                return pd.DataFrame(padded, dtype=str)
            except (UnicodeDecodeError, OSError) as exc:
                last_error = exc

        if last_error:
            raise last_error
        raise ValueError(f"Could not read CSV file: {path}")
    return pd.read_excel(path, sheet_name=0, header=None, dtype=str)


def read_best_workbook_sheet(
    path: Path,
    *,
    keywords: list[str],
    scan_rows: int,
    min_matches: int,
) -> tuple[pd.DataFrame, int, str]:
    """Select the workbook sheet whose top rows best match the ETC header."""
    keyword_keys = {
        _normalize_header_key(keyword)
        for keyword in keywords
        if str(keyword).strip()
    }
    if not keyword_keys:
        raise ValueError("header_keywords is empty in etc_merge_config.json")

    best: tuple[int, int, int, pd.DataFrame, str] | None = None
    best_score_seen = -1
    with pd.ExcelFile(path) as workbook:
        for sheet_index, sheet_name in enumerate(workbook.sheet_names):
            raw = workbook.parse(
                sheet_name=sheet_name,
                header=None,
                dtype=str,
            )
            header_idx, score = _best_header_candidate(
                raw, keyword_keys, scan_rows
            )
            best_score_seen = max(best_score_seen, score)
            if header_idx is None or score < int(min_matches):
                continue
            candidate = (score, len(raw), -sheet_index, raw, sheet_name)
            if best is None or candidate[:3] > best[:3]:
                best = candidate

    if best is None:
        raise ValueError(
            f"Header row not detected in any worksheet (need >= {min_matches} "
            f"keyword matches; best score={best_score_seen})."
        )
    score, _row_count, _sheet_order, raw, sheet_name = best
    header_idx, _ = _best_header_candidate(raw, keyword_keys, scan_rows)
    assert header_idx is not None
    print(
        f"  Selected worksheet {sheet_name!r} "
        f"(header row {header_idx + 1}, score={score})"
    )
    return raw, header_idx, sheet_name


def dataframe_from_header(
    df_raw: pd.DataFrame,
    header_idx: int,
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
    """Return the first header that matches any alias (case/space-insensitive)."""
    by_key = {_normalize_header_key(h): h for h in headers if _normalize_header_cell(h)}
    for alias in aliases or []:
        key = _normalize_header_key(alias)
        if key and key in by_key:
            return by_key[key]
    return None


def extract_merge_frame(
    path: Path,
    *,
    keywords: list[str],
    scan_rows: int,
    min_matches: int,
    merge_columns: dict[str, list[str]],
    ) -> pd.DataFrame:
    print(f"Reading: {path}")
    if path.suffix.lower() != ".csv":
        df_raw, header_idx, sheet_name = read_best_workbook_sheet(
            path,
            keywords=keywords,
            scan_rows=scan_rows,
            min_matches=min_matches,
        )
        print(f"  Workbook sheet selected: {sheet_name}")
    else:
        df_raw = read_first_sheet_raw(path)
        if df_raw.empty:
            raise ValueError(f"File is empty: {path.name}")
        header_idx = detect_header_row(
            df_raw,
            keywords,
            scan_rows=scan_rows,
            min_matches=min_matches,
        )
    headers, df = dataframe_from_header(df_raw, header_idx)
    print(f"  Header at row {header_idx + 1} ({len(headers)} cols, {len(df)} rows)")

    if not merge_columns:
        raise ValueError("merge_columns is empty in etc_merge_config.json")

    out = pd.DataFrame(index=df.index)
    missing: list[str] = []
    for canonical, aliases in merge_columns.items():
        alias_list = aliases if isinstance(aliases, list) else [aliases]
        sources: list[str] = []
        for alias in [str(a) for a in alias_list]:
            source = resolve_column(headers, [alias])
            if source and source not in sources:
                sources.append(source)

        if canonical == "reason" and not sources:
            for header in headers:
                key = _normalize_header_key(header)
                is_trc_vrc = (
                    ("trcvrc" in key)
                    or ("trc" in key and "vrc" in key)
                    or ("trc" in key and "reason" in key)
                    or ("vrc" in key and "reason" in key)
                )
                if (
                    "reason" in key
                    or "discount" in key
                    or "concession" in key
                    or is_trc_vrc
                ):
                    if header not in sources:
                        sources.append(header)

        if canonical == "reason" and sources:
            for header in headers:
                key = _normalize_header_key(header)
                is_trc_vrc = (
                    ("trcvrc" in key)
                    or ("trc" in key and "vrc" in key)
                    or ("trc" in key and "reason" in key)
                    or ("vrc" in key and "reason" in key)
                )
                if any(
                    token in key
                    for token in ("reason", "discount", "concession", "trcvrc")
                ) or is_trc_vrc:
                    if header not in sources:
                        sources.append(header)

        if canonical == "reason":
            def reason_source_priority(header: str) -> tuple[int, str]:
                key = _normalize_header_key(header)
                if key == "reason":
                    return (0, key)
                if "trcvrc" in key or ("trc" in key and "vrc" in key):
                    return (2, key)
                if "discount" in key:
                    return (1, key)
                if "reason" in key:
                    return (1, key)
                return (3, key)

            sources = sorted(sources, key=reason_source_priority)

        source = sources[0] if sources else None
        if source is None:
            missing.append(canonical)
            out[canonical] = ""
        else:
            coalesced = pd.Series("", index=df.index, dtype="object")
            for source_name in sources:
                values = df[source_name].astype(str).str.strip()
                values = values.mask(
                    values.str.casefold().isin({"", "nan", "none", "nat", "<na>"}),
                    ""
                )
                coalesced = coalesced.mask(coalesced.eq("") & values.ne(""), values)
            out[canonical] = coalesced
            print(
                f"  {canonical} <- "
                + " / ".join(repr(source_name) for source_name in sources)
            )

    if missing:
        print(f"  WARNING missing columns (left blank): {', '.join(missing)}")

    return out


def list_local_etc_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    files = [
        p
        for p in folder.rglob("*")
        if p.is_file()
        and p.suffix.lower() in EXCEL_EXTENSIONS
        and not p.name.startswith("~$")
    ]
    return sorted(files)


def merge_etc_files(
    paths: list[Path],
    config: dict,
    output_path: Path,
    *,
    strict: bool = False,
    source_column: str | None = None,
) -> Path:
    keywords = config.get("header_keywords") or []
    scan_rows = int(config.get("header_scan_rows") or 25)
    min_matches = int(config.get("min_header_matches") or 3)
    merge_columns = config.get("merge_columns") or {}

    if not paths:
        raise FileNotFoundError("No ETC files to merge.")

    print("\n" + "=" * 60)
    print(f"Merging {len(paths)} file(s)…")
    frames: list[pd.DataFrame] = []
    errors: list[str] = []

    for path in paths:
        try:
            frame = extract_merge_frame(
                path,
                keywords=keywords,
                scan_rows=scan_rows,
                min_matches=min_matches,
                merge_columns=merge_columns,
            )
            if source_column:
                frame[source_column] = path.name
            frames.append(frame)
        except Exception as exc:  # noqa: BLE001
            msg = f"{path}: {exc}"
            print(f"  ERROR {msg}")
            errors.append(msg)

    if not frames:
        raise RuntimeError(
            "No ETC files could be parsed for merge.\n" + "\n".join(errors)
        )
    if strict and errors:
        raise RuntimeError(
            "Some uploaded ETC files could not be merged; refusing partial E4 input:\n"
            + "\n".join(errors)
        )

    merged = pd.concat(frames, ignore_index=True)
    # Drop rows that are entirely blank across merge columns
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
    # CSV avoids Excel's ~1,048,576 row limit on large ETC merges.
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
    """Remove merged source downloads and prune empty directories under download_folder."""
    deleted = 0
    for path in paths:
        try:
            if path.is_file():
                path.unlink()
                deleted += 1
                print(f"Deleted download: {path}")
        except OSError as exc:
            print(f"WARNING could not delete {path}: {exc}")

    # Remove empty date/shift folders bottom-up; keep DOWNLOAD_FOLDER itself.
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

    print(f"Deleted {deleted} downloaded ETC file(s).")
    return deleted


def run_etc_download_merge(
    entity_name: str,
    from_date: str,
    to_date: str,
    *,
    download_folder: Path | None = None,
    merged_output_dir: Path | None = None,
    skip_existing: bool = SKIP_EXISTING,
    download_only: bool = DOWNLOAD_ONLY,
    delete_downloads: bool = True,
    config: dict | None = None,
    config_path: Path | None = None,
) -> Path | None:
    """
    Download + merge ETC files for entity_name and inclusive date range.
    Returns merged CSV path, or None when download_only=True.

    Optional config / config_path override etc_merge_config.json (e.g. E6).
    """
    name = str(entity_name or "").strip()
    if not name:
        raise RuntimeError("entity_name is required")

    start, end = validate_interval(from_date, to_date)
    out_download = Path(download_folder or DOWNLOAD_FOLDER)
    if not out_download.is_absolute():
        out_download = BASE_DIR / out_download
    out_download.mkdir(parents=True, exist_ok=True)

    load_env()
    if config is not None:
        merge_config = config
    elif config_path is not None:
        merge_config = load_config(Path(config_path))
    else:
        merge_config = load_config()

    print("Connecting to DB…")
    with psycopg2.connect(**connection_kwargs()) as conn:
        local_paths, _stats = download_etc_files(
            conn,
            entity_name=name,
            start=start,
            end=end,
            output_folder=out_download,
            skip_existing=skip_existing,
        )

    if download_only:
        print("\nDOWNLOAD_ONLY=True — merge skipped.")
        return None

    paths = local_paths or list_local_etc_files(out_download / safe_part(name))
    if not paths:
        paths = list_local_etc_files(out_download)
    if not paths:
        raise FileNotFoundError(
            f"No ETC files downloaded for entity={name!r} "
            f"range {start.isoformat()} → {end.isoformat()}"
        )

    merged_name = (
        f"{safe_part(name)}_{start.isoformat()}_{end.isoformat()}_merged_etc.csv"
    )
    output_dir = Path(merged_output_dir or MERGED_OUTPUT_DIR)
    if not output_dir.is_absolute():
        output_dir = BASE_DIR / output_dir
    merged_path = merge_etc_files(paths, merge_config, output_dir / merged_name)
    if delete_downloads:
        delete_downloaded_files(paths, out_download)
    else:
        print(f"Keeping {len(paths)} downloaded ETC file(s) in {out_download}")
    return merged_path


def main() -> int:
    run_etc_download_merge(ENTITY_NAME, FROM_DATE, TO_DATE)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"\nERROR: {exc}")
        sys.exit(1)
