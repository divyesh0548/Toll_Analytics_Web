"""
E15 — From-To plaza merge + Applicable Rate + DB metrics + S3.

1) Read From-plaza exempt Excel files
2) Merge To-plaza VRN from local VRN_INPUT_FOLDER (no download)
3) Merge on vehicle + SIDE; save pre-MATCH file (Yes+No), then keep MATCH=Yes
   and PAYMENT METHOD != EXEMPT
4) Applicable Rate from TC Class + Journey Type via plaza_rates, uses to plaza rates
5) Optionally upsert audit_exception_metrics (exception id 15) by Date & Time month
6) Optionally upload from_to_combined.xlsx to S3 (month-year from Date & Time)

Keywords / maps: E15_config.json
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from e15_db_update import update_db_from_dataframe

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
from common.s3_output_upload import (  # noqa: E402
    month_label_from_periods,
    upload_exception_output,
)

E4_DIR = BASE_DIR.parent / "E4"
E10_DIR = BASE_DIR.parent / "E10"
CONFIG_PATH = BASE_DIR / "E15_config.json"
VRN_DOWNLOAD_MERGE_PATH = E4_DIR / "vrn-download-merge.py"
VEHICLE_CLASS_PATH = E10_DIR / "vehicle-class.py"

# Plaza rates (E4)
if str(E4_DIR) not in sys.path:
    sys.path.insert(0, str(E4_DIR))
from common.plaza_rates_loader import PLAZA_RATES, Plaza_Rates_Apr26_onwards  # noqa: E402


def _load_vehicle_class_module():
    """Load E10/vehicle-class.py (hyphenated filename)."""
    path = VEHICLE_CLASS_PATH
    if not path.is_file():
        raise FileNotFoundError(f"vehicle-class.py not found: {path}")
    spec = importlib.util.spec_from_file_location("e10_vehicle_class", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_VEHICLE_CLASS_MOD = _load_vehicle_class_module()
WEIGHT_RANGE_INDEXES = _VEHICLE_CLASS_MOD.WEIGHT_RANGE_INDEXES

# --- Runtime inputs / flags (Website overrides via E15_* env) ---
FROM_PLAZA_FOLDER = r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\E15\from plaza"
TO_PLAZA_ENTITY_NAME = "faridpur"  # used for rate lookup + merged VRN filename
RATES_FILE = r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\E15\Faridpur_April_rate.xlsx"
OUTPUT_FOLDER = r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\E15\output"
FALLBACK_FROM_PLAZA_FOLDER = BASE_DIR / "from_plaza_input"
FALLBACK_OUTPUT_FOLDER = BASE_DIR / "output"
# Local To-plaza VRN Excel/CSV folder (searched recursively). VRN is not downloaded.
VRN_INPUT_FOLDER = r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\E15\to plaza VRNs"
INDIVIDUAL_OUTPUT_PREFIX = "from_to"
PRE_MATCH_OUTPUT_PREFIX = "from_to_pre_match"
COMBINED_OUTPUT_FILENAME = "from_to_combined.xlsx"
# plazas.plaza_identifier — required for metrics DB and S3 upload
PLAZA_IDENTIFIER = "71db8efb-ceca-4231-a35f-65a635de1126"
EXCEPTION_TYPE_ID = 15
# Date column on combined output used for S3 month/year label.
DATE_TIME_COLUMN = "Date & Time"
# Website jobs always pass E15_METRICS_DB_UPDATE=1; default True so metrics are on.
UPDATE_DB = True
DB_DRY_RUN = False
# Upload from_to_combined.xlsx to S3 + audit_exception_output_files row.
UPLOAD_OUTPUT_TO_S3 = True
# Pipeline batch period (optional). When set, metrics + S3 label use this month.
PERIOD_YEAR: int | None = None
PERIOD_MONTH: int | None = None

_CONFIG: dict | None = None

# ISO date first (combined output often writes YYYY-MM-DD). dayfirst=True alone
# can swap month/day for days 1–12 (e.g. 2026-08-01 → 8 Jan).
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)?"
)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def apply_website_env_overrides() -> None:
    """Apply E15_* env from Website job runner."""
    global FROM_PLAZA_FOLDER, VRN_INPUT_FOLDER, TO_PLAZA_ENTITY_NAME, RATES_FILE
    global OUTPUT_FOLDER, PLAZA_IDENTIFIER, COMBINED_OUTPUT_FILENAME
    global UPDATE_DB, DB_DRY_RUN, UPLOAD_OUTPUT_TO_S3
    global PERIOD_YEAR, PERIOD_MONTH

    if os.environ.get("E15_FROM_PLAZA_FOLDER", "").strip():
        FROM_PLAZA_FOLDER = os.environ["E15_FROM_PLAZA_FOLDER"].strip()
    if os.environ.get("E15_VRN_INPUT_FOLDER", "").strip():
        VRN_INPUT_FOLDER = os.environ["E15_VRN_INPUT_FOLDER"].strip()
    if os.environ.get("E15_ENTITY_NAME", "").strip():
        TO_PLAZA_ENTITY_NAME = os.environ["E15_ENTITY_NAME"].strip()
    if os.environ.get("E15_RATES_FILE", "").strip():
        RATES_FILE = os.environ["E15_RATES_FILE"].strip()
    if os.environ.get("E15_OUTPUT_FOLDER", "").strip():
        OUTPUT_FOLDER = os.environ["E15_OUTPUT_FOLDER"].strip()
    if os.environ.get("E15_OUTPUT_FILE", "").strip():
        out = Path(os.environ["E15_OUTPUT_FILE"].strip())
        OUTPUT_FOLDER = str(out.parent)
        COMBINED_OUTPUT_FILENAME = out.name
    if os.environ.get("E15_PLAZA_IDENTIFIER", "").strip():
        PLAZA_IDENTIFIER = os.environ["E15_PLAZA_IDENTIFIER"].strip()
    if "E15_METRICS_DB_UPDATE" in os.environ:
        UPDATE_DB = _env_flag("E15_METRICS_DB_UPDATE", UPDATE_DB)
    if "E15_UPLOAD_OUTPUT_TO_S3" in os.environ:
        UPLOAD_OUTPUT_TO_S3 = _env_flag("E15_UPLOAD_OUTPUT_TO_S3", UPLOAD_OUTPUT_TO_S3)
    if "E15_DB_DRY_RUN" in os.environ:
        DB_DRY_RUN = _env_flag("E15_DB_DRY_RUN", DB_DRY_RUN)

    year_raw = os.environ.get("E15_PERIOD_YEAR", "").strip()
    month_raw = os.environ.get("E15_PERIOD_MONTH", "").strip()
    if year_raw and month_raw:
        year = int(year_raw)
        month = int(month_raw)
        if not (1990 <= year <= 2100 and 1 <= month <= 12):
            raise RuntimeError(
                f"Invalid E15_PERIOD_YEAR/MONTH: {year_raw!r}/{month_raw!r}"
            )
        PERIOD_YEAR = year
        PERIOD_MONTH = month


def load_config(path: Path = CONFIG_PATH) -> dict:
    global _CONFIG
    if _CONFIG is not None:
        return _CONFIG
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open(encoding="utf-8") as fh:
        _CONFIG = json.load(fh)
    from common.mapping_store import overlay_shared_config

    _CONFIG = overlay_shared_config(_CONFIG, header_source="vrn", match_source="e15")
    return _CONFIG


def _norm_header_token(value) -> str:
    from common.header_match import normalize_header_match

    return normalize_header_match(value)


def resolve_entity_name() -> str:
    if RATES_FILE:
        return "uploaded rates workbook"
    if len(sys.argv) >= 2 and str(sys.argv[1]).strip():
        return str(sys.argv[1]).strip()
    name = str(TO_PLAZA_ENTITY_NAME or "").strip()
    if name:
        return name
    name = input("Enter To-plaza entity_name (submissions.entity_name): ").strip()
    if not name:
        raise RuntimeError("TO_PLAZA_ENTITY_NAME is required.")
    return name


def resolve_plaza_identifier() -> str:
    """plazas.plaza_identifier — CLI argv[2], then PLAZA_IDENTIFIER, then prompt."""
    if len(sys.argv) >= 3 and str(sys.argv[2]).strip():
        return str(sys.argv[2]).strip()
    value = str(PLAZA_IDENTIFIER or "").strip()
    if value:
        return value
    value = input("Enter plaza_identifier (plazas.plaza_identifier): ").strip()
    if not value:
        raise RuntimeError(
            "PLAZA_IDENTIFIER is required for metrics DB and/or S3 upload."
        )
    return value


# =========================================================
# HELPERS
# =========================================================


def parse_output_datetimes(values) -> pd.Series:
    """
    Parse Date & Time for metrics / S3 labels.

    Prefer ISO year-first (YYYY-MM-DD). Using dayfirst=True on ISO stamps
    swaps month/day for days 1–12 (2026-08-01 → 8 Jan). Fall back to
    dayfirst only for values that are not ISO-shaped.
    """
    series = pd.Series(values, dtype="object")
    text = series.map(lambda v: "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip())
    parsed = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    iso_mask = text.map(lambda s: bool(_ISO_DATETIME_RE.match(s)))
    if iso_mask.any():
        parsed.loc[iso_mask] = pd.to_datetime(
            text[iso_mask], errors="coerce", dayfirst=False
        )
    other = (~iso_mask) & text.ne("")
    if other.any():
        programs = Path(__file__).resolve().parents[1]
        if str(programs) not in sys.path:
            sys.path.insert(0, str(programs))
        from common.date_order import series_dayfirst

        parsed.loc[other] = pd.to_datetime(
            text[other],
            errors="coerce",
            format="mixed",
            dayfirst=series_dayfirst(text[other].tolist(), default=True),
        )
    return parsed


def month_periods_from_date_time(
    path: Path,
    column: str = DATE_TIME_COLUMN,
) -> list[tuple[int, int]]:
    """Unique (year, month) pairs from Date & Time on the combined output."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Output file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        frame = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    else:
        frame = pd.read_excel(path, dtype=str)
    if column not in frame.columns:
        # Case-insensitive fallback
        by_key = {str(c).strip().casefold(): c for c in frame.columns}
        resolved = by_key.get(str(column).strip().casefold())
        if not resolved:
            raise RuntimeError(
                f"{path.name} is missing {column!r} for S3 month label. "
                f"Available: {list(frame.columns)}"
            )
        column = resolved
    parsed = parse_output_datetimes(frame[column])
    periods: set[tuple[int, int]] = set()
    for ts in parsed:
        if pd.isna(ts):
            continue
        periods.add((int(ts.year), int(ts.month)))
    print(
        f"S3 months from {column!r}: {len(periods)} unique "
        f"(unreadable: {int(parsed.isna().sum())})"
    )
    if not periods:
        raise RuntimeError(
            f"No parseable {column!r} values in {path.name} — "
            "cannot build S3 month_label."
        )
    return sorted(periods)


def read_excel_smart(file_path, config: dict | None = None):
    config = config or load_config()
    header_keywords = {
        token
        for k in (config.get("header_keywords") or [])
        if (token := _norm_header_token(k))
    }
    scan_rows = int(config.get("header_scan_rows") or 25)
    min_matches = int(config.get("min_header_matches") or 2)

    try:
        df_sample = pd.read_excel(file_path, header=None, nrows=scan_rows)
        detected_row = 0
        for idx, row in df_sample.iterrows():
            row_str_cells = [_norm_header_token(x) for x in row.dropna()]
            matches = sum(
                1
                for cell in row_str_cells
                if any(kw == cell or kw in cell for kw in header_keywords)
            )
            if matches >= min_matches:
                detected_row = idx
                break
        df = pd.read_excel(file_path, skiprows=detected_row)
    except Exception:
        df = pd.read_excel(file_path)

    df.columns = [str(c).strip() for c in df.columns]
    return df


def read_table_smart(file_path, config: dict | None = None):
    """Excel with header detect, or CSV with headers already promoted (merged VRN)."""
    path = Path(file_path)
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
        df.columns = [str(c).strip() for c in df.columns]
        return df
    return read_excel_smart(path, config)


def robust_parse_time(series, config: dict | None = None):
    config = config or load_config()
    formats = list(config.get("time_formats") or [])
    null_vals = {
        str(v).strip().lower()
        for v in (config.get("null_time_values") or [])
    }

    def parse_single_val(val):
        if pd.isna(val):
            return pd.NaT
        if isinstance(val, pd.Timestamp):
            return val
        if isinstance(val, type(pd.NaT)):
            return pd.NaT
        if hasattr(val, "hour") and hasattr(val, "minute"):
            return pd.Timestamp(
                year=2000,
                month=1,
                day=1,
                hour=val.hour,
                minute=val.minute,
                second=getattr(val, "second", 0),
            )
        if isinstance(val, (int, float)):
            total_seconds = int(round(val * 86400))
            hours = (total_seconds // 3600) % 24
            minutes = (total_seconds % 3600) // 60
            seconds = total_seconds % 60
            return pd.Timestamp(
                year=2000,
                month=1,
                day=1,
                hour=hours,
                minute=minutes,
                second=seconds,
            )

        val_str = str(val).strip()
        if not val_str or val_str.lower() in null_vals:
            return pd.NaT

        for fmt in formats:
            try:
                parsed = pd.to_datetime(val_str, format=fmt)
                if pd.notna(parsed):
                    return parsed
            except Exception:
                continue

        try:
            parsed = pd.to_datetime(val_str, format="mixed")
            if pd.notna(parsed):
                return parsed
        except Exception:
            pass
        return pd.NaT

    parsed_dt = series.apply(parse_single_val)
    return pd.to_datetime(parsed_dt, errors="coerce")


def _normalize_datetime_text(value) -> str:
    """Collapse whitespace: '01-04-2026  00:05:27' → '01-04-2026 00:05:27'."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip()
    if not text or text.casefold() in {"nan", "none", "nat", "null"}:
        return ""
    return re.sub(r"\s+", " ", text)


def _parse_one_datetime(text: str, config: dict, *, day_first: bool | None = None):
    """
    Parse a single datetime string.

    Supports:
      - To-plaza VRN:  '11/26/2025 4:00:01 PM'  (US month/day + 12h AM/PM)
      - From-plaza exempt: '01-04-2026  00:05:27' (day-month + 24h)
    """
    text = _normalize_datetime_text(text)
    if not text:
        return pd.NaT

    upper = text.upper()
    has_ampm = " AM" in f" {upper}" or " PM" in f" {upper}" or upper.endswith("AM") or upper.endswith("PM")
    has_slash = "/" in text
    has_hyphen_date = bool(re.match(r"^\d{1,2}-\d{1,2}-\d{2,4}\b", text))

    # Prefer style-specific format lists first (avoids US/EU day-month swap).
    # A value above 12 in the column overrides that guess.
    preferred: list[str] = []
    if day_first is True:
        preferred.extend(config.get("datetime_formats_dayfirst") or [])
    elif day_first is False:
        preferred.extend(config.get("datetime_formats_us_ampm") or [])
    else:
        if has_ampm and has_slash:
            preferred.extend(config.get("datetime_formats_us_ampm") or [])
        if has_hyphen_date and not has_ampm:
            preferred.extend(config.get("datetime_formats_dayfirst") or [])
    preferred.extend(config.get("datetime_formats") or [])

    seen: set[str] = set()
    for fmt in preferred:
        if not fmt or fmt in seen:
            continue
        seen.add(fmt)
        try:
            parsed = pd.to_datetime(text, format=fmt)
            if pd.notna(parsed):
                return parsed
        except Exception:
            continue

    # Fallback: dayfirst for hyphen/day-month style; month-first for slash+AM/PM
    if day_first is None:
        dayfirst = has_hyphen_date or (has_slash and not has_ampm)
    else:
        dayfirst = day_first
    try:
        parsed = pd.to_datetime(text, dayfirst=dayfirst, errors="coerce")
        if pd.notna(parsed):
            return parsed
    except Exception:
        pass

    try:
        parsed = pd.to_datetime(text, dayfirst=not dayfirst, errors="coerce")
        if pd.notna(parsed):
            return parsed
    except Exception:
        pass

    return pd.NaT


def robust_parse_datetime(series, config: dict | None = None):
    config = config or load_config()

    if series is None or series.empty:
        return pd.Series(dtype="datetime64[ns]")

    if pd.api.types.is_datetime64_any_dtype(series):
        return pd.to_datetime(series)

    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import infer_day_first

    detected = infer_day_first(series.tolist())
    parsed = series.map(lambda v: _parse_one_datetime(v, config, day_first=detected))
    return pd.to_datetime(parsed, errors="coerce")


def resolve_column_name(df, possible_sources):
    """First dataframe column whose name matches any alias (df column order)."""
    normalized_sources = [_norm_header_token(s) for s in possible_sources]
    for col in df.columns:
        if _norm_header_token(col) in normalized_sources:
            return col
    return None


def resolve_column_name_preferred(df, possible_sources):
    """First alias that exists on the dataframe (alias list order wins)."""
    by_norm = {_norm_header_token(col): col for col in df.columns}
    for alias in possible_sources or []:
        key = _norm_header_token(alias)
        if key and key in by_norm:
            return by_norm[key]
    return None


def resolve_column(df, target_name, possible_sources):
    if target_name in df.columns:
        return df[target_name]
    col_name = resolve_column_name(df, possible_sources)
    if col_name is not None:
        return df[col_name]
    print(
        f"Warning: Column matching '{target_name}' not found. "
        f"Creating a blank column."
    )
    return pd.Series(np.nan, index=df.index)


# =========================================================
# MONTH-YEAR FILENAME MATCHING
# =========================================================


def extract_month_year(filename, config: dict | None = None):
    config = config or load_config()
    months = list(config.get("months") or [])
    default_year = str(config.get("default_year") or "2026")
    filename_upper = str(filename).upper()

    found_month = None
    for m in months:
        if m in filename_upper:
            found_month = m.title()
            break
    if not found_month:
        return None

    year_match = re.search(r"20\d{2}", filename_upper)
    if year_match:
        return (found_month, year_match.group(0))

    year_match_2d = re.search(r"[-_\s](\d{2})\b", filename_upper)
    if year_match_2d:
        return (found_month, "20" + year_match_2d.group(1))

    year_match_end = re.search(
        r"(\d{2})\.(xlsx|xls|csv)", filename_upper, re.IGNORECASE
    )
    if year_match_end:
        return (found_month, "20" + year_match_end.group(1))

    return (found_month, default_year)


# =========================================================
# SIDE LOGIC (dynamic: first half of lanes = Side A, rest = Side B)
# =========================================================


def _lane_number(lane_no) -> int | None:
    """Extract numeric lane id from values like L1, L10, 7, Lane 3."""
    if lane_no is None or (isinstance(lane_no, float) and pd.isna(lane_no)):
        return None
    text = str(lane_no).strip().upper()
    if not text or text in {"NAN", "NONE", "NAT", ""}:
        return None
    match = re.search(r"(\d+)", text)
    if not match:
        return None
    return int(match.group(1))


def build_dynamic_side_lookup(lane_values) -> tuple[dict[int, str], int, int]:
    """
    Infer Side A / Side B from lanes present in the file.

    Total lanes = max numeric lane id (e.g. L1..L12 → 12).
    First half (1 .. N//2) → Side A; remaining (N//2+1 .. N) → Side B.
    Examples: 10 lanes → 5/5, 12 → 6/6, 14 → 7/7, 16 → 8/8.
    """
    nums: list[int] = []
    for value in lane_values:
        n = _lane_number(value)
        if n is not None and n > 0:
            nums.append(n)
    if not nums:
        return {}, 0, 0

    max_lane = max(nums)
    half = max_lane // 2
    if half <= 0:
        # Single-lane (or N=1): treat as Side A
        return {max_lane: "Side A"}, max_lane, 0

    lookup: dict[int, str] = {}
    for n in range(1, max_lane + 1):
        lookup[n] = "Side A" if n <= half else "Side B"
    return lookup, max_lane, half


def map_lane_to_side(lane_no, side_lookup: dict[int, str]) -> str:
    n = _lane_number(lane_no)
    if n is None:
        return "Unknown"
    return side_lookup.get(n, "Unknown")


def assign_side_column(
    series: pd.Series,
    label: str,
) -> pd.Series:
    """Map a lane series to Side A / Side B using dynamic half-split."""
    lookup, max_lane, half = build_dynamic_side_lookup(series.dropna().tolist())
    if not lookup:
        print(f"Warning: no numeric lanes found for {label}; SIDE=Unknown.")
        return pd.Series(["Unknown"] * len(series), index=series.index)

    print(
        f"{label} SIDE split: max_lane={max_lane}, "
        f"Side A = L1–L{half} ({half}), "
        f"Side B = L{half + 1}–L{max_lane} ({max_lane - half})"
    )
    return series.map(lambda x: map_lane_to_side(x, lookup))


# =========================================================
# LOCAL VRN (To plaza) — no download
# =========================================================


def _load_vrn_module():
    path = VRN_DOWNLOAD_MERGE_PATH
    if not path.is_file():
        raise FileNotFoundError(f"VRN merge script not found: {path}")
    spec = importlib.util.spec_from_file_location("e4_vrn_download_merge", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_vrn_input_folder() -> Path:
    folder = Path(str(VRN_INPUT_FOLDER or "").strip())
    if not folder.is_dir():
        raise FileNotFoundError(
            f"VRN_INPUT_FOLDER not found or not a directory: {folder}\n"
            "Place To-plaza VRN Excel/CSV files there (VRN is not downloaded)."
        )
    return folder


def load_to_plaza_vrn_from_folder(entity_name: str, config: dict) -> Path:
    """Merge local To-plaza VRN Excel/CSV from VRN_INPUT_FOLDER (no DB download)."""
    vrn_cfg = config.get("vrn_merge") or {}
    if not vrn_cfg.get("merge_columns"):
        raise RuntimeError("E15_config.json vrn_merge.merge_columns is empty.")

    folder = resolve_vrn_input_folder()
    vrn_mod = _load_vrn_module()
    paths = vrn_mod.list_local_files(folder)
    if not paths:
        raise FileNotFoundError(
            f"No VRN Excel/CSV files found under: {folder}\n"
            "Place To-plaza VRN files in VRN_INPUT_FOLDER (no download)."
        )

    out_dir = Path(str(OUTPUT_FOLDER or "").strip() or FALLBACK_OUTPUT_FOLDER)
    out_dir.mkdir(parents=True, exist_ok=True)
    merged_name = f"{vrn_mod.safe_part(entity_name)}_local_merged_vrn.csv"

    # The shared E4 VRN module has no entity-level date_order_for() helper.
    # It infers date order from each input file inside merge_vrn_files(); an
    # empty override lets that per-file inference run, with day-first fallback
    # for ambiguous values.
    date_order = ""
    print(
        "VRN date order will be detected from each input file "
        "(ambiguous dates default to day-first)."
    )

    print(f"Local VRN folder: {folder}")
    print(f"Found {len(paths)} VRN file(s)")
    merged_path = vrn_mod.merge_vrn_files(
        paths,
        vrn_cfg,
        out_dir / merged_name,
        date_order,
    )
    print(f"VRN merge columns: {list((vrn_cfg.get('merge_columns') or {}).keys())}")
    print(f"Merged To-plaza VRN: {merged_path}")
    return Path(merged_path)


# =========================================================
# CORE MERGING ENGINE
# =========================================================


def process_and_merge(
    from_path,
    to_path,
    config: dict | None = None,
    pre_match_output_path: str | Path | None = None,
):
    config = config or load_config()
    to_aliases = config.get("to_plaza_column_aliases") or {}
    from_aliases = config.get("from_plaza_column_aliases") or {}
    hours_override = os.environ.get("E15_MATCH_MAX_HOURS", "").strip()
    configured_hours = config.get("match_max_hours")
    match_max_hours = float(hours_override or (2 if configured_hours is None else configured_hours))
    if not np.isfinite(match_max_hours) or match_max_hours < 0:
        raise ValueError("E15 time difference must be a finite, non-negative number of hours.")
    min_vrn_len = int(config.get("min_vrn_length") or 6)
    custom_keep = str(
        config.get("from_plaza_custom_keep_value") or "exception"
    ).strip().lower()

    print("\n--------------------------------------------------")
    print("Processing matched pair:")
    print(f" From-plaza file: {from_path}")
    print(f" To-plaza VRN:    {to_path}")
    print("--------------------------------------------------")

    from_df = read_excel_smart(from_path, config)
    to_df = read_table_smart(to_path, config)

    from_df.columns = [str(c).strip() for c in from_df.columns]
    to_df.columns = [str(c).strip().upper() for c in to_df.columns]

    # Normalize From-plaza column names via config aliases
    from_rename = {}
    alias_lookup: dict[str, str] = {}
    for canonical, names in from_aliases.items():
        for name in names or []:
            alias_lookup[str(name).strip().upper()] = canonical
    for col in from_df.columns:
        col_clean = str(col).strip().upper()
        if col_clean in alias_lookup:
            from_rename[col] = alias_lookup[col_clean]
    from_df = from_df.rename(columns=from_rename)

    # Filter From-plaza — keep exception rows only
    if "Custom" in from_df.columns:
        from_df["Custom"] = from_df["Custom"].astype(str).str.strip().str.lower()
        from_df = from_df[from_df["Custom"] == custom_keep].copy()
    else:
        print(
            "Warning: 'Custom' column not found in From-plaza file. "
            "Skipping exception filtering."
        )

    # Clean From-plaza VRN
    if "Veh Reg No." in from_df.columns:
        from_df["Veh Reg No."] = (
            from_df["Veh Reg No."]
            .astype(str)
            .str.upper()
            .str.replace(" ", "", regex=False)
            .str.strip()
        )
        from_df = from_df[from_df["Veh Reg No."].str.len() > min_vrn_len].copy()
    else:
        print("Error: 'Veh Reg No.' column not found in From-plaza file.")
        return None

    # Map sides dynamically from each plaza's max lane (first half A, rest B)
    if "Lane No" in from_df.columns:
        from_df["SIDE"] = assign_side_column(from_df["Lane No"], "From-plaza")
    else:
        from_df["SIDE"] = "Unknown"

    to_lane_col = resolve_column_name(to_df, to_aliases.get("lane") or [])
    if to_lane_col:
        to_df["SIDE"] = assign_side_column(to_df[to_lane_col], "To-plaza")
    else:
        to_df["SIDE"] = "Unknown"

    # Datetimes
    date_time_col = (
        "Date & Time"
        if "Date & Time" in from_df.columns
        else (
            "DATE & TIME"
            if "DATE & TIME" in from_df.columns
            else from_df.columns[0]
        )
    )
    from_df["DATE_TIME_FROM"] = robust_parse_datetime(
        from_df[date_time_col], config
    )

    to_date_col = resolve_column_name(to_df, to_aliases.get("datetime") or [])
    if to_date_col:
        to_df["DATE_TIME_TO"] = robust_parse_datetime(to_df[to_date_col], config)
    else:
        to_df["DATE_TIME_TO"] = pd.NaT

    from_df = from_df[from_df["DATE_TIME_FROM"].notna()].copy()
    to_df = to_df[to_df["DATE_TIME_TO"].notna()].copy()

    # Clean To-plaza VRN
    vrn_col_to = resolve_column_name(to_df, to_aliases.get("vehicle") or [])
    if vrn_col_to:
        to_df["CLEAN_VRN"] = (
            to_df[vrn_col_to]
            .astype(str)
            .str.upper()
            .str.replace(" ", "", regex=False)
            .str.strip()
        )
    else:
        to_df["CLEAN_VRN"] = ""

    to_subset = pd.DataFrame(index=to_df.index)
    to_subset["Veh Reg No."] = to_df["CLEAN_VRN"]
    to_subset["SIDE"] = to_df["SIDE"]
    to_subset["DATE_TIME_TO"] = to_df["DATE_TIME_TO"]
    to_subset["PAYMENT METHOD"] = resolve_column(
        to_df, "PAYMENT METHOD", to_aliases.get("PAYMENT METHOD") or []
    )
    to_subset["SVC FARE"] = resolve_column(
        to_df, "SVC FARE", to_aliases.get("SVC FARE") or []
    )
    to_subset["DESCRIPTION"] = resolve_column(
        to_df, "DESCRIPTION", to_aliases.get("DESCRIPTION") or []
    )
    to_subset["CCH TRANSACTION ID"] = resolve_column(
        to_df, "CCH TRANSACTION ID", to_aliases.get("CCH TRANSACTION ID") or []
    )
    # VRN class is usually "MVC" (see vrn_merge.merge_columns → TC Class).
    to_subset["TC Class"] = resolve_column(
        to_df,
        "TC Class",
        ["MVC", "TC Class", "AVC", "CCH CLASS", "TAG CLASS"]
        + list(config.get("tc_class_column_aliases") or [])
        + list((config.get("to_plaza_column_aliases") or {}).get("TC Class") or []),
    )
    # Journey Type is not present on VRN exports — leave blank; rates default to single.
    to_subset["Journey Type"] = resolve_column(
        to_df,
        "Journey Type",
        (config.get("journey_type_column_aliases") or [])
        + list(
            (config.get("to_plaza_column_aliases") or {}).get("Journey Type") or []
        ),
    )

    # A normal merge on vehicle + side creates every possible pair before
    # checking the time window. Repeated vehicles can expand this into tens of
    # millions of rows. Use a nearest-time as-of join instead, retaining one
    # candidate per From-plaza row.
    from_df = from_df.reset_index(drop=True)
    from_df["_E15_FROM_ORDER"] = np.arange(len(from_df), dtype=np.int64)
    to_subset = to_subset.reset_index(drop=True)
    to_subset["_E15_TO_ORDER"] = np.arange(len(to_subset), dtype=np.int64)

    def nearest_by_vehicle_side(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
        left_sorted = left.sort_values(
            ["DATE_TIME_FROM", "Veh Reg No.", "SIDE"], kind="mergesort"
        )
        right_sorted = right.sort_values(
            ["DATE_TIME_TO", "Veh Reg No.", "SIDE", "_E15_TO_ORDER"],
            kind="mergesort",
        )
        # For identical To-plaza timestamps, preserve the first source row as
        # the candidate, matching the old input-order tie preference.
        right_sorted = right_sorted.drop_duplicates(
            subset=["Veh Reg No.", "SIDE", "DATE_TIME_TO"], keep="first"
        )
        joined = pd.merge_asof(
            left_sorted,
            right_sorted.drop(columns=["_E15_TO_ORDER"]),
            left_on="DATE_TIME_FROM",
            right_on="DATE_TIME_TO",
            by=["Veh Reg No.", "SIDE"],
            direction="nearest",
            allow_exact_matches=True,
        )
        return joined.sort_values("_E15_FROM_ORDER", kind="mergesort").drop(
            columns=["_E15_FROM_ORDER"], errors="ignore"
        )

    # Persist the nearest candidate before the existing MATCH / EXEMPT filters.
    merged = nearest_by_vehicle_side(from_df, to_subset)
    merged["TIME_DIFF_HOURS"] = (
        (merged["DATE_TIME_FROM"] - merged["DATE_TIME_TO"]).abs()
        / pd.Timedelta(hours=1)
    )
    merged["MATCH"] = merged["TIME_DIFF_HOURS"].apply(
        lambda x: "Yes" if (pd.notna(x) and x <= match_max_hours) else "No"
    )

    if pre_match_output_path:
        pre_path = Path(pre_match_output_path)
        pre_path.parent.mkdir(parents=True, exist_ok=True)
        match_counts = (
            merged["MATCH"].astype(str).str.strip().str.upper().value_counts()
            if "MATCH" in merged.columns
            else {}
        )
        merged.to_csv(pre_path, index=False, encoding="utf-8-sig")
        print(
            f"Saved pre-MATCH nearest-candidate CSV ({len(merged)} rows, "
            f"Yes={int(match_counts.get('YES', 0))}, "
            f"No={int(match_counts.get('NO', 0))}): {pre_path}"
        )

    # The prior all-pairs join filtered EXEMPT payment rows and then retained
    # the nearest remaining match. Excluding EXEMPT candidates before the
    # nearest-time lookup gives that same final business result without
    # materializing the candidate cross-product.
    non_exempt_to = to_subset[
        to_subset["PAYMENT METHOD"].astype(str).str.strip().str.upper() != "EXEMPT"
    ].copy()
    merged = nearest_by_vehicle_side(from_df, non_exempt_to)
    merged["TIME_DIFF_HOURS"] = (
        (merged["DATE_TIME_FROM"] - merged["DATE_TIME_TO"]).abs()
        / pd.Timedelta(hours=1)
    )
    merged["MATCH"] = merged["TIME_DIFF_HOURS"].apply(
        lambda x: "Yes" if (pd.notna(x) and x <= match_max_hours) else "No"
    )

    if "MATCH" in merged.columns:
        match_clean = merged["MATCH"].astype(str).str.strip().str.upper()
        before_match_count = len(merged)
        merged = merged[match_clean == "YES"].copy()
        print(
            f"MATCH filter applied: "
            f"{before_match_count - len(merged)} rows with MATCH != YES removed."
        )
    else:
        print("Warning: MATCH column not found.")

    if "PAYMENT METHOD" in merged.columns:
        payment_method_clean = (
            merged["PAYMENT METHOD"].astype(str).str.strip().str.upper()
        )
        before_exempt_count = len(merged)
        merged = merged[payment_method_clean != "EXEMPT"].copy()
        print(
            f"EXEMPT filter applied: "
            f"{before_exempt_count - len(merged)} EXEMPT rows removed."
        )
    else:
        print(
            "Warning: PAYMENT METHOD column not found. EXEMPT filter skipped."
        )

    if not merged.empty:
        merged = merged.sort_values(by="TIME_DIFF_HOURS", ascending=True)
        merged = merged.drop_duplicates(
            subset=["Veh Reg No.", "DATE_TIME_FROM"], keep="first"
        )

    print(f"SUCCESS: Merged pair successfully. Total Rows: {len(merged)}")
    return merged


# =========================================================
# APPLICABLE RATE (TC Class + Journey Type → plaza_rates)
# =========================================================


def _normalize_value_key(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip().lower()
    text = re.sub(r"[\s_\-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text in {"", "nan", "none", "nat"}:
        return ""
    return text


def _vehicle_class_label_indexes() -> dict[str, int]:
    """Indexes from E10 vehicle-class.py WEIGHT_RANGE_INDEXES + OSV=6."""
    lookup: dict[str, int] = {}
    for _bound, idx, label in WEIGHT_RANGE_INDEXES:
        key = _normalize_value_key(label)
        if key:
            lookup[key] = int(idx)
    lookup[_normalize_value_key("OSV")] = 6
    return lookup


def build_tc_class_index_lookup(config: dict) -> dict[str, int]:
    """
    Index map:
      - base labels from vehicle-class.py (Car→1 … MAV→5, OSV→6)
      - plus aliases in E15_config tc_class_index_map (index → name list)
    """
    lookup = _vehicle_class_label_indexes()
    raw = config.get("tc_class_index_map") or {}
    for idx_raw, names in raw.items():
        idx = int(idx_raw)
        for name in names or []:
            key = _normalize_value_key(name)
            if key:
                lookup[key] = idx
    if not lookup:
        raise RuntimeError("tc_class_index_map / vehicle-class labels produced empty lookup")
    return lookup


def build_tc_class_skip_set(config: dict) -> set[str]:
    return {
        _normalize_value_key(v)
        for v in (config.get("tc_class_skip_list") or [])
        if _normalize_value_key(v)
    }


def build_journey_type_lookup(config: dict) -> dict[str, str]:
    """Alias → plaza_rates key (single / return / local)."""
    lookup: dict[str, str] = {}
    for category, names in (config.get("journey_type_map") or {}).items():
        cat = str(category).strip().lower()
        if not cat:
            continue
        lookup[_normalize_value_key(cat)] = cat
        for name in names or []:
            key = _normalize_value_key(name)
            if key:
                lookup[key] = cat
    if not lookup:
        raise RuntimeError("journey_type_map is empty in E15_config.json")
    return lookup


def parse_rate_cutover_date(config: dict) -> date:
    """First day when Plaza_Rates_Apr26_onwards applies (default: after April 2026)."""
    raw = str(config.get("rate_cutover_date") or "2026-05-01").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid rate_cutover_date: {raw!r}") from exc


def select_plaza_rates_book(read_d: date, cutover: date) -> dict:
    """Return the job's uploaded workbook rates; local maps are not a fallback."""
    from common.uploaded_rates import load_uploaded_rate_book, require_uploaded_rates_file

    return load_uploaded_rate_book(require_uploaded_rates_file(RATES_FILE, "E15"))


def resolve_rate_date_series(df: pd.DataFrame, config: dict) -> tuple[pd.Series, str]:
    """Pick best datetime column for rate cutover (To-plaza first, then From)."""
    candidates: list[str] = [
        "DATE_TIME_TO",
        "DATE_TIME_FROM",
        "Date & Time",
        "Date & Time_TO",
    ]
    for alias in config.get("to_plaza_column_aliases", {}).get("datetime") or []:
        text = str(alias).strip()
        if text and text not in candidates:
            candidates.append(text)
    for alias in (config.get("from_plaza_column_aliases") or {}).get("Date & Time") or []:
        text = str(alias).strip()
        if text and text not in candidates:
            candidates.append(text)

    for candidate in candidates:
        if candidate not in df.columns:
            continue
        parsed = pd.to_datetime(df[candidate], errors="coerce", format="mixed")
        if parsed.notna().any():
            return parsed, candidate

    # Last resort: Source Month like "APR 2026" / "Apr 2026"
    if "Source Month" in df.columns:
        months = {
            "jan": 1,
            "feb": 2,
            "mar": 3,
            "apr": 4,
            "may": 5,
            "jun": 6,
            "jul": 7,
            "aug": 8,
            "sep": 9,
            "oct": 10,
            "nov": 11,
            "dec": 12,
        }

        def _parse_source_month(value):
            text = str(value or "").strip()
            if not text or text.lower() in {"nan", "none"}:
                return pd.NaT
            parts = text.replace("-", " ").replace("/", " ").split()
            if len(parts) < 2:
                return pd.NaT
            mon = months.get(parts[0][:3].lower())
            try:
                year = int(parts[1])
            except ValueError:
                return pd.NaT
            if not mon:
                return pd.NaT
            # Use mid-month day for cutover comparison
            return pd.Timestamp(year=year, month=mon, day=15)

        parsed = df["Source Month"].map(_parse_source_month)
        if parsed.notna().any():
            return pd.to_datetime(parsed), "Source Month"

    return pd.Series([pd.NaT] * len(df), index=df.index), ""


def lookup_journey_rate(
    entity_name: str,
    rates_book: dict,
    journey_key: str,
    class_index: int,
) -> float:
    if isinstance(rates_book.get(journey_key), dict):
        rates = rates_book[journey_key]
        if class_index not in rates:
            raise RuntimeError(f"Uploaded rates workbook has no {journey_key!r} rate for class index {class_index}")
        return float(rates[class_index])
    key = str(entity_name or "").strip()
    plaza = rates_book.get(key) or rates_book.get(key.lower())
    if plaza is None:
        book = (
            "PLAZA_RATES"
            if rates_book is PLAZA_RATES
            else "Plaza_Rates_Apr26_onwards"
        )
        raise RuntimeError(f"Entity {entity_name!r} not found in plaza rates ({book})")
    journey_rates = plaza.get(journey_key) if isinstance(plaza, dict) else None
    if not isinstance(journey_rates, dict):
        raise RuntimeError(f"No {journey_key!r} rates for entity {entity_name!r}")
    if class_index not in journey_rates:
        raise RuntimeError(
            f"No {journey_key!r} rate for class index {class_index} "
            f"on entity {entity_name!r}"
        )
    return float(journey_rates[class_index])


def apply_applicable_rates(
    df: pd.DataFrame,
    config: dict,
    entity_name: str,
) -> pd.DataFrame:
    """
    Add Applicable Rate from TC Class index + Journey Type using plaza_rates.
    Date after April 2026 (on/after rate_cutover_date) → Plaza_Rates_Apr26_onwards.
    Unknown non-skipped TC Class / Journey Type stops the run.
    """
    if df is None or df.empty:
        return df

    # Alias order matters: To-plaza TC Class_TO, then From-plaza TC Class.
    # Do not use FARE CATEGORY here (it holds mop labels like EXEMPT).
    tc_aliases = list(config.get("tc_class_column_aliases") or []) or [
        "TC Class_TO",
        "TC Class",
    ]
    journey_aliases = list(config.get("journey_type_column_aliases") or [])
    tc_col = resolve_column_name_preferred(df, tc_aliases)
    journey_col = resolve_column_name_preferred(df, journey_aliases)

    # Journey Type is usually absent in VRN files — default to single below.
    if not tc_col:
        raise RuntimeError(
            "Cannot compute Applicable Rate — missing TC Class column. "
            f"Available: {list(df.columns)}"
        )

    out_col = str(config.get("applicable_rate_output") or "Applicable Rate").strip()
    if not out_col:
        out_col = "Applicable Rate"

    cutover = parse_rate_cutover_date(config)
    tc_lookup = build_tc_class_index_lookup(config)
    skip_set = build_tc_class_skip_set(config)
    journey_lookup = build_journey_type_lookup(config)

    # Prefer To-plaza class when present; fill blanks from From-plaza TC Class only.
    tc_series = df[tc_col].copy()
    for alt in ("TC Class_TO", "TC Class"):
        if alt in df.columns and alt != tc_col:
            empty = ~tc_series.map(lambda v: bool(_normalize_value_key(v)))
            if bool(empty.any()):
                tc_series = tc_series.where(~empty, df[alt])

    default_journey = str(config.get("default_journey_type") or "single").strip() or "single"
    default_journey_key = _normalize_value_key(default_journey) or "single"
    if journey_col:
        journey_series = df[journey_col].copy()
        for alt in ("Journey Type_TO", "Journey Type"):
            if alt in df.columns and alt != journey_col:
                empty = ~journey_series.map(lambda v: bool(_normalize_value_key(v)))
                if bool(empty.any()):
                    journey_series = journey_series.where(~empty, df[alt])
    else:
        journey_series = pd.Series(default_journey, index=df.index)
        print(
            f"Journey Type column not present — using default {default_journey!r} "
            "for all rows (VRN files do not include journey type)."
        )

    empty_journey = ~journey_series.map(lambda v: bool(_normalize_value_key(v)))
    if bool(empty_journey.any()):
        print(
            f"WARNING: {int(empty_journey.sum()):,} row(s) missing Journey Type — "
            f"defaulting to {default_journey!r}"
        )
        journey_series = journey_series.where(~empty_journey, default_journey)

    date_series, date_col_used = resolve_rate_date_series(df, config)
    if not date_col_used:
        raise RuntimeError(
            "Cannot apply date-based rates — no datetime column found "
            f"(need DATE_TIME_TO / DATE_TIME_FROM / Date & Time). "
            f"Available: {list(df.columns)}"
        )
    print(
        f"Rate date column: {date_col_used!r} "
        f"(before {cutover.isoformat()} → PLAZA_RATES; "
        f"on/after → Plaza_Rates_Apr26_onwards)"
    )
    print(
        f"Rate TC Class column: {tc_col!r}; "
        f"Journey Type column: {journey_col!r} "
        f"(default={default_journey!r})"
    )

    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.non_tollable import is_non_tollable_class

    rates: list[float | None] = []
    rated = 0
    skipped = 0
    non_tollable = 0
    used_old = 0
    used_apr26 = 0
    missing_date = 0
    unknown_tc: set[str] = set()
    unknown_journey: set[str] = set()

    for tc_raw, journey_raw, ts in zip(
        tc_series.tolist(),
        journey_series.tolist(),
        date_series.tolist(),
    ):
        tc_key = _normalize_value_key(tc_raw)
        journey_key = _normalize_value_key(journey_raw) or default_journey_key

        if tc_key and tc_key in skip_set:
            rates.append(None)
            skipped += 1
            continue

        if is_non_tollable_class(tc_raw):
            rates.append(None)
            non_tollable += 1
            continue

        if ts is None or pd.isna(ts):
            rates.append(None)
            missing_date += 1
            continue

        if not tc_key:
            rates.append(None)
            continue

        if tc_key not in tc_lookup:
            unknown_tc.add(str(tc_raw).strip())
            rates.append(None)
            continue

        journey_cat = journey_lookup.get(journey_key)
        if journey_cat is None:
            unknown_journey.add(str(journey_raw).strip() or default_journey)
            rates.append(None)
            continue

        class_index = tc_lookup[tc_key]
        read_d = pd.Timestamp(ts).date()
        rates_book = select_plaza_rates_book(read_d, cutover)
        if rates_book is Plaza_Rates_Apr26_onwards:
            used_apr26 += 1
        else:
            used_old += 1
        rate = lookup_journey_rate(entity_name, rates_book, journey_cat, class_index)
        rates.append(rate)
        rated += 1

    if unknown_tc:
        raise RuntimeError(
            "Unknown TC Class value(s) not in vehicle-class / tc_class_index_map — "
            "stopping: " + ", ".join(sorted(repr(v) for v in unknown_tc))
        )
    if unknown_journey:
        raise RuntimeError(
            "Unknown Journey Type value(s) not in journey_type_map — stopping: "
            + ", ".join(sorted(repr(v) for v in unknown_journey))
        )

    result = df.copy()
    result[out_col] = rates
    if non_tollable:
        print(
            f"Kept {non_tollable:,} non-tollable vehicle class row(s) "
            "with no Applicable Rate (no TC class index)."
        )
    total_amount = float(pd.to_numeric(result[out_col], errors="coerce").fillna(0).sum())
    print(
        f"Applicable Rate for entity {entity_name!r}: "
        f"{rated}/{len(result)} rated "
        f"(PLAZA_RATES={used_old}, Apr26_onwards={used_apr26}"
        + (f", missing date={missing_date}" if missing_date else "")
        + (f", skipped TC={skipped}" if skipped else "")
        + (f", non-tollable={non_tollable}" if non_tollable else "")
        + f"), Total Amount={total_amount:,.2f}"
    )
    return result


# =========================================================
# MAIN BATCH PROCESSING ROUTINE
# =========================================================


def main() -> int:
    apply_website_env_overrides()
    from common.uploaded_rates import require_uploaded_rates_file

    require_uploaded_rates_file(RATES_FILE, "E15")
    print("=" * 60)
    print("E15 — From-plaza exempt + local To-plaza VRN merge")
    print(f"UPDATE_DB = {UPDATE_DB}")
    print(f"DB_DRY_RUN = {DB_DRY_RUN}")
    print(f"UPLOAD_OUTPUT_TO_S3 = {UPLOAD_OUTPUT_TO_S3}")
    if PERIOD_YEAR and PERIOD_MONTH:
        print(f"PERIOD = {PERIOD_YEAR}-{PERIOD_MONTH:02d} (pipeline rollup)")
    print("=" * 60)

    config = load_config()
    entity_name = resolve_entity_name()
    print(f"TO_PLAZA_ENTITY_NAME: {entity_name}")
    print(f"VRN_INPUT_FOLDER: {VRN_INPUT_FOLDER}")
    plaza_identifier = ""
    if UPDATE_DB or UPLOAD_OUTPUT_TO_S3:
        plaza_identifier = resolve_plaza_identifier()
        print(f"PLAZA_IDENTIFIER: {plaza_identifier}")
        print(f"EXCEPTION_TYPE_ID: {EXCEPTION_TYPE_ID}")
    else:
        print("Metrics/S3: skipped (both flags off)")

    from_folder = str(FROM_PLAZA_FOLDER or "").strip()
    output_folder = str(OUTPUT_FOLDER or "").strip()
    fallback_from = str(FALLBACK_FROM_PLAZA_FOLDER)
    fallback_out = str(FALLBACK_OUTPUT_FOLDER)
    individual_prefix = str(INDIVIDUAL_OUTPUT_PREFIX or "from_to")
    pre_match_prefix = str(PRE_MATCH_OUTPUT_PREFIX or "from_to_pre_match")
    combined_filename = str(COMBINED_OUTPUT_FILENAME or "from_to_combined.xlsx")

    if os.path.exists(from_folder):
        from_dir = from_folder
        output_dir = output_folder or fallback_out
    else:
        print("\nWarning: Could not access configured From-plaza folder.")
        print("\nCreating local folder for execution:")
        from_dir = fallback_from
        output_dir = fallback_out
        os.makedirs(from_dir, exist_ok=True)
        print(f" - Place From-plaza Excel files in: '{from_dir}'")

    os.makedirs(output_dir, exist_ok=True)

    from_files = [
        f
        for f in os.listdir(from_dir)
        if f.endswith((".xlsx", ".xls", ".csv")) and not f.startswith("~$")
    ]
    if not from_files:
        print(f"No From-plaza files found in: {from_dir}")
        return 1

    print("\nScanning From-plaza folder:")
    print(f" -> '{from_dir}': found {len(from_files)} files: {from_files}")

    print("-" * 60)
    print("Loading / merging local To-plaza VRN…")
    vrn_path = load_to_plaza_vrn_from_folder(entity_name, config)

    all_merged_dfs = []
    success_count = 0

    for name in from_files:
        from_path = os.path.join(from_dir, name)
        my = extract_month_year(name, config)
        try:
            if my and isinstance(my, tuple):
                month_label = f"{my[0]} {my[1]}"
                ind_filename = f"{individual_prefix}_{my[0]}_{my[1]}.xlsx"
                pre_match_filename = (
                    f"{pre_match_prefix}_{my[0]}_{my[1]}.csv"
                )
            else:
                month_label = Path(name).stem
                ind_filename = f"{individual_prefix}_{Path(name).stem}.xlsx"
                pre_match_filename = (
                    f"{pre_match_prefix}_{Path(name).stem}.csv"
                )

            pre_match_path = os.path.join(output_dir, pre_match_filename)
            merged_df = process_and_merge(
                from_path,
                vrn_path,
                config,
                pre_match_output_path=pre_match_path,
            )
            if merged_df is not None and not merged_df.empty:
                merged_df = apply_applicable_rates(
                    merged_df, config, entity_name
                )

                merged_df.insert(0, "Source Month", month_label)
                ind_out_path = os.path.join(output_dir, ind_filename)
                merged_df.to_excel(ind_out_path, index=False)
                print(f"Saved individual sheet to: {ind_out_path}")
                all_merged_dfs.append(merged_df)
                success_count += 1
            else:
                print(
                    "No data remaining after MATCH = YES and "
                    "PAYMENT METHOD != EXEMPT filtering."
                )
        except Exception as e:
            print(f"ERROR processing {name}: {e}")

    if all_merged_dfs:
        print("\nCombining all processed files into one single Excel file...")
        final_combined_df = pd.concat(all_merged_dfs, ignore_index=True)

        if "MATCH" in final_combined_df.columns:
            final_combined_df = final_combined_df[
                final_combined_df["MATCH"].astype(str).str.strip().str.upper()
                == "YES"
            ].copy()

        if "PAYMENT METHOD" in final_combined_df.columns:
            final_combined_df = final_combined_df[
                final_combined_df["PAYMENT METHOD"]
                .astype(str)
                .str.strip()
                .str.upper()
                != "EXEMPT"
            ].copy()

        # Ensure Applicable Rate present (re-apply if filtered changed set)
        rate_col = str(config.get("applicable_rate_output") or "Applicable Rate")
        if rate_col not in final_combined_df.columns:
            final_combined_df = apply_applicable_rates(
                final_combined_df, config, entity_name
            )

        out_path = os.path.join(output_dir, combined_filename)
        try:
            final_combined_df.to_excel(out_path, index=False)
            print("\n====================================")
            print("COMBINED FILE EXPORTED SUCCESSFULLY")
            print("====================================")
            print(f"Path: {out_path}")
            print(f"Final Output Rows: {len(final_combined_df)}")
            if rate_col in final_combined_df.columns:
                total_amt = float(
                    pd.to_numeric(final_combined_df[rate_col], errors="coerce")
                    .fillna(0)
                    .sum()
                )
                print(f"Total Applicable Rate: {total_amt:,.2f}")
        except Exception as e:
            print(f"\nCould not write directly to {out_path}")
            print(f"Reason: {e}")
            fallback_path = os.path.join(output_dir, combined_filename)
            print(f"Exporting to: {fallback_path}")
            final_combined_df.to_excel(fallback_path, index=False)
            out_path = fallback_path
            print("COMBINED FILE EXPORTED SUCCESSFULLY TO FALLBACK PATH")

        dry_run = bool(DB_DRY_RUN)
        pipeline_period = PERIOD_YEAR is not None and PERIOD_MONTH is not None

        if UPDATE_DB:
            print("-" * 60)
            print(
                f"Updating metrics table "
                f"(exception_type_id={EXCEPTION_TYPE_ID})…"
            )
            date_col_cfg = str(
                (config.get("columns") or {}).get("date_time") or DATE_TIME_COLUMN
            )
            update_db_from_dataframe(
                final_combined_df,
                plaza_identifier,
                exception_type_id=int(EXCEPTION_TYPE_ID),
                dry_run=dry_run,
                date_aliases=[
                    date_col_cfg,
                    DATE_TIME_COLUMN,
                    "DATE_TIME_FROM",
                    "DATE_TIME_TO",
                ],
                rate_aliases=[rate_col, "Applicable Rate"],
                force_period=(
                    (int(PERIOD_YEAR), int(PERIOD_MONTH))
                    if pipeline_period
                    else None
                ),
            )
        else:
            print("UPDATE_DB=False — metrics table not updated.")

        if UPLOAD_OUTPUT_TO_S3:
            print("-" * 60)
            if pipeline_period:
                month_periods = [(int(PERIOD_YEAR), int(PERIOD_MONTH))]
                print(
                    f"S3 month label from pipeline period "
                    f"{PERIOD_YEAR}-{PERIOD_MONTH:02d}"
                )
            else:
                print(
                    f"Reading {DATE_TIME_COLUMN!r} from combined output "
                    "for S3 month label…"
                )
                month_periods = month_periods_from_date_time(Path(out_path))
            label = month_label_from_periods(month_periods)
            print(
                f"Uploading {Path(out_path).name} to S3 "
                f"(month_label={label!r}, months={len(month_periods)})…"
            )
            upload_exception_output(
                out_path,
                plaza_identifier,
                exception_type_id=int(EXCEPTION_TYPE_ID),
                month_label=label,
                dry_run=dry_run,
            )
        else:
            print("UPLOAD_OUTPUT_TO_S3=False — combined output not uploaded.")
    else:
        print(
            "\nNo data was successfully merged. Combined file was not created."
        )
        if UPDATE_DB:
            print("UPDATE_DB skipped — no combined data.")
        if UPLOAD_OUTPUT_TO_S3:
            print("S3 upload skipped — no combined data.")

    print("\n====================================")
    print(
        f"BATCH RUN COMPLETED: {success_count}/{len(from_files)} "
        f"FROM-PLAZA FILE(S) PROCESSED SUCCESSFULLY"
    )
    print(f"Merged output saved in: {output_dir}")
    print(f"To-plaza VRN used: {vrn_path}")
    print("FINAL CONDITION:")
    print("MATCH = YES")
    print("PAYMENT METHOD != EXEMPT")
    print("====================================")
    return 0 if success_count else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"\nERROR: {exc}")
        sys.exit(1)
