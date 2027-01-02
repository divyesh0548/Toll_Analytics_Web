"""
E9 — Unsettled ETC amounts by month.

1. Read ETC files from ETC_INPUT_FOLDER.
2. Keep the columns listed in e9_config.json.
3. Keep rows whose Settlement Type is UNSETTLED and write that file.
4. Read dates from the output file → year/month buckets.
5. Count rows and sum Amount. Skip amount 0, empty, or NA.
6. Optionally upsert audit_exception_metrics (exception id 9).
   An existing year+month is always overwritten with the new count and amount.
7. Optionally upload the output file to S3 (month-year label from those dates).

Run:
  1. Set ETC_INPUT_FOLDER and PLAZA_IDENTIFIER below
  2. python Main_E9.py
"""

from __future__ import annotations

import csv
import json
import os
import re
import sys
import traceback
import zipfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import pandas as pd
import psycopg2
from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
from common.s3_output_upload import (  # noqa: E402
    month_label_from_periods,
    upload_exception_output,
)


def _metrics_table_name() -> str:
    name = (
        os.getenv("Exception_Metrics_Table", "").strip()
        or os.getenv("EXCEPTION_METRICS_TABLE", "").strip()
        or "audit_exception_metrics"
    )
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise RuntimeError(f"Invalid Exception_Metrics_Table: {name!r}")
    return name

CONFIG_PATH = BASE_DIR / "e9_config.json"
WEBSITE_ENV = BASE_DIR.parent.parent / "Website" / "backend" / ".env"

# --- Runtime inputs / flags (Website overrides via E9_* env) ---
ETC_INPUT_FOLDER = r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\E9\ETC"
PLAZA_IDENTIFIER = "94ecdec1-550c-4b4c-a94d-1df3b5fb4ac6"
EXCEPTION_TYPE_ID = 9
OUTPUT_FILE = BASE_DIR / "output" / "e9_unsettled.csv"
# Write monthly totals into audit_exception_metrics.
Metrics_DB_Update = True
DB_DRY_RUN = False
# Upload e9_unsettled.csv to S3 + audit_exception_output_files row.
UPLOAD_OUTPUT_TO_S3 = True


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def apply_website_env_overrides() -> None:
    """Apply E9_* env from Website job runner."""
    global ETC_INPUT_FOLDER, PLAZA_IDENTIFIER, OUTPUT_FILE
    global Metrics_DB_Update, DB_DRY_RUN, UPLOAD_OUTPUT_TO_S3

    if os.environ.get("E9_ETC_INPUT_FOLDER", "").strip():
        ETC_INPUT_FOLDER = os.environ["E9_ETC_INPUT_FOLDER"].strip()
    if os.environ.get("E9_OUTPUT_FILE", "").strip():
        OUTPUT_FILE = Path(os.environ["E9_OUTPUT_FILE"].strip())
    if os.environ.get("E9_PLAZA_IDENTIFIER", "").strip():
        PLAZA_IDENTIFIER = os.environ["E9_PLAZA_IDENTIFIER"].strip()
    if "E9_METRICS_DB_UPDATE" in os.environ:
        Metrics_DB_Update = _env_flag("E9_METRICS_DB_UPDATE", Metrics_DB_Update)
    if "E9_UPLOAD_OUTPUT_TO_S3" in os.environ:
        UPLOAD_OUTPUT_TO_S3 = _env_flag("E9_UPLOAD_OUTPUT_TO_S3", UPLOAD_OUTPUT_TO_S3)
    if "E9_DB_DRY_RUN" in os.environ:
        DB_DRY_RUN = _env_flag("E9_DB_DRY_RUN", DB_DRY_RUN)

COLUMN_KEYS = ("reader_read_time", "settlement_type", "amount")

EXCEL_EXTENSIONS = {".xlsx", ".xls", ".xlsm", ".csv"}
HEADER_SCAN_ROWS = 25

_BLANK = {"", "na", "n/a", "null", "none", "nat", "nan", "-"}
_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d/%m/%Y",
)


def _header_cell(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).replace("\n", " ").replace("\r", " ").strip()
    return " ".join(text.split())


def _header_key(value) -> str:
    from common.header_match import normalize_header_match

    return normalize_header_match(value)


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open(encoding="utf-8") as handle:
        config = json.load(handle)
    missing = [
        key
        for key in (*COLUMN_KEYS, "unsettled_value")
        if not str(config.get(key) or "").strip()
    ]
    if missing:
        raise RuntimeError(f"{path.name} is missing: {', '.join(missing)}")
    return config


def column_name(config: dict, key: str) -> str:
    return str(config[key]).strip()


def column_names(config: dict) -> tuple[str, str, str]:
    return tuple(column_name(config, key) for key in COLUMN_KEYS)


def column_aliases(config: dict, key: str) -> list[str]:
    """Return Website DB aliases first, with this program's header as fallback."""
    db_keys = {
        "reader_read_time": "read_datetime",
        "settlement_type": "settlement_type",
        "amount": "net_settlement_amt",
    }
    aliases: list[str] = []
    try:
        from common.mapping_store import alias_list

        aliases.extend(alias_list("column_alias", db_keys[key]))
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: Could not load E09 header aliases from Website DB: {exc}")

    fallback = column_name(config, key)
    seen = {_header_key(value) for value in aliases if _header_key(value)}
    if fallback and _header_key(fallback) not in seen:
        aliases.append(fallback)
    return aliases or [fallback]


def column_alias_groups(config: dict) -> tuple[list[str], list[str], list[str]]:
    return tuple(column_aliases(config, key) for key in COLUMN_KEYS)


def list_etc_files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        raise FileNotFoundError(
            f"ETC folder not found: {folder}\n"
            "Set ETC_INPUT_FOLDER at the top of Main_E9.py."
        )
    files = sorted(
        path
        for path in folder.rglob("*")
        if path.is_file()
        and path.suffix.lower() in EXCEL_EXTENSIONS
        and not path.name.startswith("~$")
    )
    if not files:
        raise FileNotFoundError(f"No ETC files in {folder}")
    return files


def detect_header_row(
    df_raw: pd.DataFrame, alias_groups: tuple[list[str], list[str], list[str]]
) -> int:
    wanted = [
        {_header_key(alias) for alias in aliases if _header_key(alias)}
        for aliases in alias_groups
    ]
    limit = min(HEADER_SCAN_ROWS, len(df_raw))
    best_idx = None
    best_score = -1
    for row_idx in range(limit):
        cells = {_header_key(value) for value in df_raw.iloc[row_idx].tolist()}
        cells.discard("")
        score = sum(1 for group in wanted if group.intersection(cells))
        if score > best_score:
            best_score = score
            best_idx = row_idx
    if best_idx is None or best_score < 1:
        raise LookupError(", ".join(names))
    return best_idx


def missing_column_names(
    headers: list[str],
    names: tuple[str, str, str],
    alias_groups: tuple[list[str], list[str], list[str]],
) -> list[str]:
    found = {_header_key(header) for header in headers}
    return [
        name
        for name, aliases in zip(names, alias_groups)
        if not found.intersection(
            {_header_key(alias) for alias in aliases if _header_key(alias)}
        )
    ]


def resolve_header(headers: list[str], aliases: list[str]) -> str:
    keys = {_header_key(alias) for alias in aliases if _header_key(alias)}
    if not keys:
        raise LookupError(aliases)
    for header in headers:
        if _header_key(header) in keys:
            return header
    raise LookupError(", ".join(aliases))


def read_etc_file(path: Path, config: dict) -> pd.DataFrame:
    print(f"Reading: {path.name}")
    names = column_names(config)
    time_name, type_name, amount_name = names
    alias_groups = column_alias_groups(config)
    print(
        "  Header aliases: "
        + "; ".join(
            f"{name}={aliases!r}"
            for name, aliases in zip(names, alias_groups)
        )
    )
    if path.suffix.lower() == ".csv":
        # ETC exports can contain occasional extra trailing fields. Read rows
        # with the CSV parser directly so those rows do not make pandas reject
        # the entire upload; the E9 calculation only uses the named columns.
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        width = max((len(row) for row in rows), default=0)
        raw = pd.DataFrame(
            [row + [""] * (width - len(row)) for row in rows],
            dtype=str,
        )
    else:
        raw = pd.read_excel(path, sheet_name=0, header=None, dtype=str)
    if raw.empty:
        raise ValueError(f"File is empty: {path.name}")
    try:
        header_idx = detect_header_row(raw, alias_groups)
    except LookupError as exc:
        raise LookupError(f"{path.name}: not detected: {exc}") from exc
    headers = [_header_cell(value) for value in raw.iloc[header_idx].tolist()]
    while headers and headers[-1] == "":
        headers.pop()
    missing = missing_column_names(headers, names, alias_groups)
    if missing:
        raise LookupError(f"{path.name}: not detected: {', '.join(missing)}")
    body = raw.iloc[header_idx + 1 :, : len(headers)].copy()
    body.columns = headers
    body = body.dropna(how="all").reset_index(drop=True)
    time_col = resolve_header(headers, alias_groups[0])
    type_col = resolve_header(headers, alias_groups[1])
    amount_col = resolve_header(headers, alias_groups[2])
    print(f"  Header at row {header_idx + 1} ({len(body)} rows)")
    return pd.DataFrame(
        {
            time_name: body[time_col].map(_header_cell),
            type_name: body[type_col].map(_header_cell),
            amount_name: body[amount_col].map(_header_cell),
        }
    )


def unsettled_value_keys(expected) -> set[str]:
    """Normalize one or more configured Settlement Type values.

    A string may contain comma-separated alternatives, as in e9_config.json;
    lists/tuples/sets are also accepted for future config editing.
    """
    if isinstance(expected, str):
        values = expected.split(",")
    elif isinstance(expected, (list, tuple, set)):
        values = expected
    else:
        values = [expected]
    return {
        key
        for value in values
        if (key := _header_key(value))
    }


def is_unsettled(value, expected) -> bool:
    """Return true when a Settlement Type matches any configured value."""
    value_key = _header_key(value)
    return bool(value_key) and value_key in unsettled_value_keys(expected)


_MONTH_FIRST_FORMATS = (
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m-%d-%Y %H:%M:%S",
    "%m-%d-%Y %H:%M",
    "%m/%d/%Y",
    "%m-%d-%Y",
)


def parse_datetime(value, *, day_first: bool | None = None) -> datetime | None:
    text = _header_cell(value)
    if text.casefold() in _BLANK:
        return None
    formats = _DATE_FORMATS
    if day_first is False:
        formats = _MONTH_FIRST_FORMATS + _DATE_FORMATS
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    parsed = pd.to_datetime(
        text,
        dayfirst=True if day_first is not False else False,
        errors="coerce",
    )
    if pd.isna(parsed):
        return None
    return parsed.to_pydatetime()


def parse_amount(value) -> float | None:
    """None when the amount must not be counted: empty, NA, or zero."""
    text = _header_cell(value).replace(",", "").replace("₹", "")
    if text.casefold() in _BLANK:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if abs(number) <= 1e-9:
        return None
    return number


EMPTY_FILTER_STATUS = "empty_filter"
EMPTY_FILTER_NOTES = "No UNSETTLED rows after filters"
NO_AMOUNT_STATUS = "no_amount"
NO_AMOUNT_NOTES = "No countable unsettled amounts"


def months_from_reader_time(df: pd.DataFrame, config: dict) -> list[tuple[int, int]]:
    """Distinct (year, month) from Reader Read Time — used when filters leave 0 rows."""
    if df is None or df.empty:
        return []
    time_name, _type_name, _amount_name = column_names(config)
    if time_name not in df.columns:
        return []
    pairs: set[tuple[int, int]] = set()
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import infer_day_first, value_dayfirst

    values = df[time_name].tolist()
    inferred_day_first = infer_day_first(values)
    file_day_first = True if inferred_day_first is None else inferred_day_first
    for raw in values:
        when = parse_datetime(
            raw,
            day_first=value_dayfirst(raw, default=file_day_first),
        )
        if when is None:
            continue
        pairs.add((int(when.year), int(when.month)))
    return sorted(pairs)


def zero_month_rows(
    periods: list[tuple[int, int]],
    *,
    status: str = EMPTY_FILTER_STATUS,
    notes: str = EMPTY_FILTER_NOTES,
) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple[int, int]] = set()
    for year, month in periods:
        key = (int(year), int(month))
        if key in seen or not (1 <= key[1] <= 12):
            continue
        seen.add(key)
        rows.append(
            {
                "year": key[0],
                "month": key[1],
                "total_count": 0,
                "total_amount": 0.0,
                "status": status,
                "notes": notes,
            }
        )
    return rows


def monthly_totals(unsettled: pd.DataFrame, config: dict) -> list[dict]:
    """
    Build year/month totals from Reader Read Time + Amount on the unsettled
    output (or an equivalent frame with the same column names).
    """
    time_name, _type_name, amount_name = column_names(config)
    if time_name not in unsettled.columns or amount_name not in unsettled.columns:
        raise RuntimeError(
            "Output is missing date/amount columns for monthly totals. "
            f"Need {time_name!r} and {amount_name!r}. "
            f"Available: {list(unsettled.columns)}"
        )

    buckets: dict[tuple[int, int], dict] = defaultdict(lambda: {"rows": 0, "amount": 0.0})
    skipped_date = 0
    skipped_amount = 0
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import infer_day_first, value_dayfirst

    values = unsettled[time_name].tolist()
    inferred_day_first = infer_day_first(values)
    file_day_first = True if inferred_day_first is None else inferred_day_first
    for time_raw, amount_raw in zip(
        values,
        unsettled[amount_name].tolist(),
    ):
        amount = parse_amount(amount_raw)
        if amount is None:
            skipped_amount += 1
            continue
        when = parse_datetime(
            time_raw,
            day_first=value_dayfirst(time_raw, default=file_day_first),
        )
        if when is None:
            skipped_date += 1
            continue
        bucket = buckets[(when.year, when.month)]
        bucket["rows"] += 1
        bucket["amount"] += amount
    print(
        f"Skipped for totals — amount 0/empty/NA: {skipped_amount}, "
        f"unreadable time: {skipped_date}"
    )
    rows = []
    for (year, month), bucket in sorted(buckets.items()):
        rows.append(
            {
                "year": year,
                "month": month,
                "total_count": bucket["rows"],
                "total_amount": round(bucket["amount"], 2),
                "status": None,
                "notes": None,
            }
        )
        print(
            f"  {year}-{month:02d}: count={bucket['rows']:,}, "
            f"amount={bucket['amount']:,.2f}"
        )
    return rows


def load_output_file(path: Path = OUTPUT_FILE) -> pd.DataFrame:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Output file not found: {path}")
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def _analytics_connection_kwargs() -> dict:
    # Docker: Compose injects Website/backend/.env into the process (file absent).
    values = dotenv_values(WEBSITE_ENV) if WEBSITE_ENV.is_file() else {}
    host = str(values.get("DB_HOST") or os.getenv("DB_HOST") or "").strip()
    port = str(values.get("DB_PORT") or os.getenv("DB_PORT") or "5432").strip()
    user = str(values.get("DB_USER") or os.getenv("DB_USER") or "").strip()
    password = str(
        values.get("DB_PASSWORD")
        if values.get("DB_PASSWORD") is not None
        else os.getenv("DB_PASSWORD", "")
    )
    database = (
        str(values.get("NHIT_DB") or "").strip()
        or str(values.get("ANALYTICS_DB_NAME") or os.getenv("ANALYTICS_DB_NAME") or "").strip()
        or str(values.get("Toll_Analytics_DB") or os.getenv("Toll_Analytics_DB") or "").strip()
        or str(values.get("DB_NAME") or os.getenv("DB_NAME") or "").strip()
    )
    if not host and not WEBSITE_ENV.is_file():
        raise FileNotFoundError(
            f"Env file not found: {WEBSITE_ENV} (and DB_HOST not in process env)"
        )
    missing = [
        name
        for name, value in (
            ("DB_HOST", host),
            ("DB_PORT", port),
            ("DB_USER", user),
            ("DB_NAME", database),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(f"Missing required keys in {WEBSITE_ENV}: {', '.join(missing)}")
    return {
        "host": host,
        "port": int(port),
        "user": user,
        "password": password,
        "database": database,
    }


def resolve_plaza_identifier() -> str:
    plaza = str(PLAZA_IDENTIFIER or "").strip()
    if not plaza:
        raise RuntimeError(
            "Set PLAZA_IDENTIFIER at the top of Main_E9.py "
            "(required for metrics DB and S3 upload)."
        )
    return plaza


def update_exception_metrics(
    rows: list[dict],
    plaza_identifier: str,
    *,
    dry_run: bool = False,
) -> None:
    plaza = str(plaza_identifier or "").strip()
    if not plaza:
        raise RuntimeError(
            "Set PLAZA_IDENTIFIER at the top of Main_E9.py. "
            "The unsettled file was written, but audit metrics were not updated."
        )
    if not rows:
        print("No monthly totals to write.")
        return

    kwargs = _analytics_connection_kwargs()
    metrics_table = _metrics_table_name()
    print(f"Target DB: {kwargs['database']}.{metrics_table}")
    print(f"plaza_identifier: {plaza}")
    print(f"exception_type_id: {EXCEPTION_TYPE_ID}")
    print(f"Months to sync: {len(rows)}" + (" (dry run)" if dry_run else ""))

    insert_sql = f"""
        INSERT INTO {metrics_table} (
            plaza_identifier, exception_type_id, year, month,
            total_amount, total_count, status, notes, created_at, updated_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
    """
    update_sql = f"""
        UPDATE {metrics_table}
        SET total_amount = %s,
            total_count = %s,
            status = %s,
            notes = %s,
            updated_at = NOW()
        WHERE plaza_identifier = %s
          AND exception_type_id = %s
          AND year = %s
          AND month = %s
    """
    with psycopg2.connect(**kwargs) as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT code FROM audit_exception_types WHERE id = %s",
                (EXCEPTION_TYPE_ID,),
            )
            found = cursor.fetchone()
            if found is None:
                raise RuntimeError(
                    f"audit_exception_types has no id {EXCEPTION_TYPE_ID}."
                )
            print(f"Exception code: {found[0]}")
            cursor.execute(
                "SELECT 1 FROM plazas WHERE plaza_identifier = %s",
                (plaza,),
            )
            if cursor.fetchone() is None:
                raise RuntimeError(f"plaza_identifier {plaza!r} was not found in plazas.")
            cursor.execute(
                f"""
                SELECT year, month, total_count, total_amount
                FROM {metrics_table}
                WHERE plaza_identifier = %s AND exception_type_id = %s
                """,
                (plaza, EXCEPTION_TYPE_ID),
            )
            existing = {
                (int(year), int(month)): (int(count or 0), Decimal(str(amount or 0)))
                for year, month, count, amount in cursor.fetchall()
            }
            for row in rows:
                year = int(row["year"])
                month = int(row["month"])
                new_count = int(row["total_count"])
                new_amount = Decimal(str(row["total_amount"])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                status = row.get("status")
                notes = row.get("notes")
                if status is not None:
                    status = str(status).strip() or None
                if notes is not None:
                    notes = str(notes).strip() or None
                current = existing.get((year, month))
                if current is None:
                    print(
                        f"  {year}-{month:02d}: INSERT count={new_count:,}, "
                        f"amount={new_amount:,.2f}"
                        + (f", status={status}" if status else "")
                        + (" [dry-run]" if dry_run else "")
                    )
                    if not dry_run:
                        cursor.execute(
                            insert_sql,
                            (
                                plaza,
                                EXCEPTION_TYPE_ID,
                                year,
                                month,
                                new_amount,
                                new_count,
                                status,
                                notes,
                            ),
                        )
                    continue
                old_count, old_amount = current
                print(
                    f"  {year}-{month:02d}: UPDATE "
                    f"count {old_count:,} -> {new_count:,}, "
                    f"amount {old_amount:,.2f} -> {new_amount:,.2f}"
                    + (f", status={status}" if status else "")
                    + (" [dry-run]" if dry_run else "")
                )
                if not dry_run:
                    cursor.execute(
                        update_sql,
                        (
                            new_amount,
                            new_count,
                            status,
                            notes,
                            plaza,
                            EXCEPTION_TYPE_ID,
                            year,
                            month,
                        ),
                    )
        if dry_run:
            conn.rollback()
        else:
            conn.commit()


def main() -> int:
    apply_website_env_overrides()
    print("=" * 60)
    print("E9 — UNSETTLED ETC rows by month")
    print(f"ETC_INPUT_FOLDER = {ETC_INPUT_FOLDER!r}")
    print(f"Metrics_DB_Update = {Metrics_DB_Update}")
    print(f"DB_DRY_RUN = {DB_DRY_RUN}")
    print(f"UPLOAD_OUTPUT_TO_S3 = {UPLOAD_OUTPUT_TO_S3}")
    print("=" * 60)
    config = load_config()
    unsettled_value = config["unsettled_value"]
    accepted_unsettled_values = unsettled_value_keys(unsettled_value)
    if not accepted_unsettled_values:
        raise RuntimeError("E09 unsettled_value must contain at least one value.")
    print(
        "Settlement Type values counted as unsettled: "
        + ", ".join(str(value).strip() for value in (
            unsettled_value.split(",")
            if isinstance(unsettled_value, str)
            else unsettled_value
        ) if str(value).strip())
    )
    frames = []
    for path in list_etc_files(Path(ETC_INPUT_FOLDER)):
        try:
            frames.append(read_etc_file(path, config))
        except (zipfile.BadZipFile, OSError) as exc:
            print(f"SKIP corrupt file {path.name}: {exc}")
    if not frames:
        raise RuntimeError("No readable ETC files.")
    merged = pd.concat(frames, ignore_index=True)
    # Capture months before UNSETTLED filter may drop every row.
    months_hint = months_from_reader_time(merged, config)
    type_name = column_name(config, "settlement_type")
    unsettled = merged.loc[
        merged[type_name].map(
            lambda value: _header_key(value) in accepted_unsettled_values
        )
    ].copy()
    print(f"UNSETTLED rows: {len(unsettled)} of {len(merged)}")
    if unsettled.empty and months_hint:
        print(
            f"No UNSETTLED rows — will mark {len(months_hint)} month(s) as empty: "
            + ", ".join(f"{y}-{m:02d}" for y, m in months_hint)
        )

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    unsettled.to_csv(OUTPUT_FILE, index=False, encoding="utf-8-sig")
    print(f"Wrote: {OUTPUT_FILE}")

    plaza_id = resolve_plaza_identifier()
    dry_run = bool(DB_DRY_RUN)

    # Empty after UNSETTLED filter — still mark Reader Read Time months as zeros.
    if unsettled.empty:
        print("UNSETTLED output is empty — skipping amount totals / S3 upload.")
        if not months_hint:
            print("No Reader Read Time months found before filter. DB not updated.")
            return 0
        OUTPUT_FILE.unlink(missing_ok=True)
        zeros = zero_month_rows(
            months_hint,
            status=EMPTY_FILTER_STATUS,
            notes=EMPTY_FILTER_NOTES,
        )
        print("-" * 60)
        print(
            f"Updating audit_exception_metrics (exception_type_id={EXCEPTION_TYPE_ID}) "
            f"with zeros — {EMPTY_FILTER_NOTES}"
        )
        update_exception_metrics(zeros, plaza_id, dry_run=dry_run)
        return 0

    # Months/years come from dates on the written output file.
    print("-" * 60)
    print(f"Reading dates from output for monthly totals: {OUTPUT_FILE}")
    output_df = load_output_file(OUTPUT_FILE)
    totals = monthly_totals(output_df, config)
    if not totals:
        periods = months_from_reader_time(unsettled, config) or list(months_hint)
        if not periods:
            print("No months with countable Amount and no date months. DB not updated.")
            return 0
        print(
            "No countable Amount — writing zero metrics for "
            f"{len(periods)} month(s)."
        )
        OUTPUT_FILE.unlink(missing_ok=True)
        zeros = zero_month_rows(
            periods,
            status=NO_AMOUNT_STATUS,
            notes=NO_AMOUNT_NOTES,
        )
        print("-" * 60)
        print(
            f"Updating audit_exception_metrics (exception_type_id={EXCEPTION_TYPE_ID}) "
            f"with zeros — {NO_AMOUNT_NOTES}"
        )
        update_exception_metrics(zeros, plaza_id, dry_run=dry_run)
        return 0

    output_periods = {
        (int(row["year"]), int(row["month"])) for row in totals
    }
    no_output_periods = [period for period in months_hint if period not in output_periods]
    no_output_rows = zero_month_rows(
        no_output_periods,
        status=EMPTY_FILTER_STATUS,
        notes="No countable E09 output for this input month",
    )
    if no_output_rows:
        print(
            "E09 input month(s) with no output: "
            + ", ".join(
                f"{year}-{month:02d}" for year, month in no_output_periods
            )
        )

    if Metrics_DB_Update:
        print("-" * 60)
        print(
            f"Updating audit_exception_metrics (exception_type_id={EXCEPTION_TYPE_ID}) "
            f"for {len(totals)} month(s)…"
        )
        update_exception_metrics([*totals, *no_output_rows], plaza_id, dry_run=dry_run)
    elif no_output_rows:
        # No-output months are audit outcomes, so persist them even when normal
        # metrics publishing is disabled for this run.
        update_exception_metrics(no_output_rows, plaza_id, dry_run=dry_run)
    else:
        print("Metrics_DB_Update=False — audit_exception_metrics not updated.")

    if not UPLOAD_OUTPUT_TO_S3:
        print("UPLOAD_OUTPUT_TO_S3=False — output file not uploaded.")
        return 0

    month_periods = [(int(row["year"]), int(row["month"])) for row in totals]
    label = month_label_from_periods(month_periods)
    print("-" * 60)
    print(
        f"Uploading {OUTPUT_FILE.name} to S3 "
        f"(month_label={label!r}, months={len(month_periods)})…"
    )
    upload_exception_output(
        OUTPUT_FILE,
        plaza_id,
        exception_type_id=int(EXCEPTION_TYPE_ID),
        month_label=label,
        dry_run=dry_run,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        print(f"\nERROR: {type(exc).__name__}: {exc}")
        sys.exit(1)
