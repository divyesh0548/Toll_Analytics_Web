"""
E5 — Invalid lookup query (IHMCL class check for 2-axle and above).

1) Read an invalid-table Excel/CSV
2) Split by Charged Vehicle Class into two sheets:
     - "Upto Lcv"          → VC20, VC4, VC5, VC9 only (no IHMCL scrape)
     - "2-axel and above"  → all other charged classes
3) Reuse recent IHMCL cache/upload data; scrape only missing VRNs
4) Compare Correct Vehicle Class to IHMCL Mapper Vehicle Class by
   tc_class_index_map index (not free text)
5) Add column Matched = "yes" when indexes match (all rows kept)
6) On both sheets: map NPCI Class Desc and Correct Vehicle Class to rate
   indexes, Exception Value = Correct single rate - NPCI single rate
7) Optionally upsert audit_exception_metrics (exception id 5) for all months:
     - Upto Lcv: all rows, Impact by Reader Read Time month
     - 2-axel and above: Matched=yes only, same aggregation     
     - Always overwrite existing month with the new count and amount
8) Optional S3 upload of the workbook when UPLOAD_OUTPUT_TO_S3=True:
     - Before upload, drop 2-axel rows where Matched is empty or No
     - S3 file name includes exception code, plaza, month-year label

Different from E5_main.py:
  - Splits by Charged Vehicle Class first
  - Only scrapes the 2-axle+ sheet
  - Matches by class index (Correct vs IHMCL mapper)
  - Marks Matched instead of dropping non-matches (local Excel keeps all)

Run:
  1. Set INPUT_FILE, ENTITY_NAME, PLAZA_IDENTIFIER below
  2. python Main_E5.py

DB update only (existing workbook):
  python invalid_lookup_db_update.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
from common.s3_output_upload import (  # noqa: E402
    month_label_from_periods,
    upload_exception_output,
)
from common.scrape_export import (  # noqa: E402
    announce_scrape_export_and_exit,
    resolve_scrape_mode,
    write_vehicles_export,
)
from common.selenium_scrape_config import load_selenium_scrape_config  # noqa: E402

CONFIG_JSON = BASE_DIR / "e5_config.json"
OUTPUT_DIR = BASE_DIR / "output"
MERGED_OUTPUT_HINT: Path = OUTPUT_DIR

# Import plaza rates (same module used by E5_main)
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
from common.plaza_rates_loader import PLAZA_RATES, Plaza_Rates_Apr26_onwards  # noqa: E402

# ---------------------------------------------------------------------------
# Runtime inputs (Website overrides via E5_* / SCRAPE_* env)
# ---------------------------------------------------------------------------
INPUT_FILE = BASE_DIR / "invalid_table_mahasamudram.csv"  # change to your invalid Excel/CSV
ENTITY_NAME = "patgaon"  # plaza_rates key for single-journey rates
RATES_FILE = "C:\\Divyesh\\Toll Analytics Dashboard\\Exeption Programs\\E5\\Mahasamudram rates Apr'26 onwards.xlsx"
UPLOADED_RATE_BOOK: dict | None = None
PLAZA_IDENTIFIER = "501d2c27-3630-4ddd-a375-03e61f0fd4d6"
PLAZA_NAME = ""
EXCEPTION_TYPE_ID = 5
UPDATE_DB = True  # False = write Excel only, skip audit_exception_metrics
DB_DRY_RUN = False
# Upload filtered invalid_lookup workbook to S3 + audit_exception_output_files row.
UPLOAD_OUTPUT_TO_S3 = True
# True  = IHMCL_bot_selenium.py (Selenium Chrome)
# False = IHMCL_bot.py (legacy non-selenium path)
# Overridden by Website/backend/.env (SCRAPE_ENABLED / SCRAPE_USE_GRID).
USE_SELENIUM = True
# Used only when USE_SELENIUM=True. True = Selenium Grid; False = local Chrome.
USE_SELENIUM_GRID = False
SKIP_SCRAPE = False  # True = split sheets only, no IHMCL
# Optional pre-scraped IHMCL Excel/CSV (Vehicle Number + Mapper Vehicle Class).
IHMCL_INPUT_FILE = ""
E5_DATE_SOURCE_FILE = ""
MATCHED_YES = {"yes", "y", "true", "1"}


def _standalone_ihmcl_checkpoint_runtime():
    """Build the backend cache/S3 runtime using Website/backend/.env."""
    backend_root = BASE_DIR.parent.parent / "Website" / "backend"
    env_file = backend_root / ".env"
    if str(backend_root) not in sys.path:
        sys.path.insert(0, str(backend_root))

    from dotenv import load_dotenv

    if env_file.is_file():
        load_dotenv(env_file, override=False)

    required = (
        "AWS_REGION",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_S3_BUCKET_NAME",
    )
    missing = [name for name in required if not os.getenv(name, "").strip()]
    if missing:
        raise RuntimeError(
            "Standalone E05 IHMCL checkpointing needs these settings from "
            f"{env_file}: {', '.join(missing)}"
        )

    from flask import Flask

    from config import config_by_name
    from app.extensions import db
    import app.services.exception_job_worker as worker

    app = Flask("e5_standalone_checkpoint_publisher")
    config_name = os.getenv("FLASK_ENV", "production")
    app.config.from_object(config_by_name.get(config_name, config_by_name["default"]))
    db.init_app(app)
    return app, worker, env_file


def _download_standalone_ihmcl_scrape_cache(cache_dir: Path, runtime) -> int:
    """Stage recent shared S3 scrape cache files before computing missing VRNs."""
    app, worker, _env_file = runtime
    with app.app_context():
        count = worker._download_recent_ihmcl_scrape_cache(cache_dir)
    print(
        f"Standalone E05 staged {count:,} recent IHMCL cache file(s) from S3.",
        flush=True,
    )
    return count


def _start_standalone_ihmcl_checkpoint_publisher(cache_dir: Path, runtime):
    """Start timed S3/DB checkpoints for a direct E05 scrape.

    Website-managed jobs already have a publisher in the backend worker.
    """
    if os.getenv("E5_CHECKPOINT_PUBLISHER_MANAGED", "").strip().lower() in {
        "1", "true", "yes", "on"
    }:
        return None

    app, worker, env_file = runtime

    try:
        interval_seconds = max(
            60,
            int(os.getenv("E5_IHMCL_S3_CHECKPOINT_INTERVAL_SECONDS", "300")),
        )
    except ValueError:
        interval_seconds = 300

    standalone_sessions_dir = (
        cache_dir / "sessions" / f"standalone_{uuid.uuid4().hex[:12]}"
    )
    os.environ["E5_IHMCL_CHECKPOINT_DIR"] = str(standalone_sessions_dir.resolve())
    publisher = worker._IhmclScrapeCacheCheckpointPublisher(
        cache_dir,
        str(uuid.uuid4()),
        app,
        interval_seconds=interval_seconds,
        sessions_dir=standalone_sessions_dir,
    )
    publisher.start()
    print(
        "Standalone IHMCL checkpointing enabled: "
        f"S3 + DB every {interval_seconds} seconds (credentials from {env_file})",
        flush=True,
    )
    return publisher


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def apply_website_env_overrides() -> None:
    """Apply E5_* / scrape env from Website job runner."""
    global INPUT_FILE, ENTITY_NAME, PLAZA_IDENTIFIER, PLAZA_NAME, UPDATE_DB, DB_DRY_RUN
    global UPLOAD_OUTPUT_TO_S3, USE_SELENIUM, USE_SELENIUM_GRID, SKIP_SCRAPE
    global IHMCL_INPUT_FILE, MERGED_OUTPUT_HINT, RATES_FILE, E5_DATE_SOURCE_FILE

    local_only = _env_flag("E5_LOCAL_ONLY", False)

    if os.environ.get("E5_INPUT_FILE", "").strip():
        INPUT_FILE = Path(os.environ["E5_INPUT_FILE"].strip())
    if os.environ.get("E5_ENTITY_NAME", "").strip():
        ENTITY_NAME = os.environ["E5_ENTITY_NAME"].strip()
    if os.environ.get("E5_RATES_FILE", "").strip():
        RATES_FILE = os.environ["E5_RATES_FILE"].strip()
    if os.environ.get("E5_PLAZA_IDENTIFIER", "").strip():
        PLAZA_IDENTIFIER = os.environ["E5_PLAZA_IDENTIFIER"].strip()
    if os.environ.get("E5_PLAZA_NAME", "").strip():
        PLAZA_NAME = os.environ["E5_PLAZA_NAME"].strip()
    if "E5_METRICS_DB_UPDATE" in os.environ:
        UPDATE_DB = _env_flag("E5_METRICS_DB_UPDATE", UPDATE_DB)
    if "E5_UPLOAD_OUTPUT_TO_S3" in os.environ:
        UPLOAD_OUTPUT_TO_S3 = _env_flag("E5_UPLOAD_OUTPUT_TO_S3", UPLOAD_OUTPUT_TO_S3)
    if "E5_DB_DRY_RUN" in os.environ:
        DB_DRY_RUN = _env_flag("E5_DB_DRY_RUN", DB_DRY_RUN)
    if os.environ.get("E5_IHMCL_INPUT_FILE", "").strip():
        IHMCL_INPUT_FILE = os.environ["E5_IHMCL_INPUT_FILE"].strip()
        SKIP_SCRAPE = False  # uploaded data seeds lookup; missing VRNs may be scraped
    if local_only:
        # Special-purpose local runs must use only the supplied IHMCL file and
        # any explicitly staged local cache; never scrape or contact S3.
        SKIP_SCRAPE = True
    if os.environ.get("E5_DATE_SOURCE_FILE", "").strip():
        E5_DATE_SOURCE_FILE = os.environ["E5_DATE_SOURCE_FILE"].strip()
    if "E5_SKIP_SCRAPE" in os.environ and not IHMCL_INPUT_FILE:
        SKIP_SCRAPE = _env_flag("E5_SKIP_SCRAPE", SKIP_SCRAPE)
    if os.environ.get("E5_OUTPUT_DIR", "").strip():
        MERGED_OUTPUT_HINT = Path(os.environ["E5_OUTPUT_DIR"].strip())
    else:
        MERGED_OUTPUT_HINT = OUTPUT_DIR

    # Shared scrape flags from Website/backend/.env (all web-scrape programs).
    scrape = load_selenium_scrape_config(program="E5")
    USE_SELENIUM = bool(scrape.get("use_selenium", USE_SELENIUM))
    USE_SELENIUM_GRID = bool(scrape.get("use_grid", USE_SELENIUM_GRID))

CHARGED_CLASS_COLUMN = "Charged Vehicle Class"
CORRECT_CLASS_COLUMN = "Correct Vehicle Class"
NPCI_CLASS_COLUMN = "NPCI Class Desc"
DATE_COLUMN_ALIASES = [
    "Reader Read Time",
    "Exit Txn Reader TS",
    "Exit Txn TS",
    "Switch Txn TS",
    "Status Updated On",
    "Settlement Date",
    "Tag Read Date Time",
    "Date & Time",
]
# First match wins among these aliases for the VRN column on the input file.
VEHICLE_COLUMN_ALIASES = [
    "Licence Plate No",
    "Veh Reg No.",
    "Veh Reg No",
    "Vehicle Number",
    "Vehicle No",
    "Vehicle Reg No",
    "Reg No",
]

# Charged classes kept on sheet "Upto Lcv" (not scraped).
UPTO_LCV_CLASSES = ["VC20", "VC4", "VC5", "VC9"]

SHEET_UPTO_LCV = "Upto Lcv"
SHEET_TWO_AXLE = "2-axel and above"
# ---------------------------------------------------------------------------


def load_config(path: Path = CONFIG_JSON) -> dict:
    config = {}
    if path.is_file():
        with path.open(encoding="utf-8") as fh:
            config = json.load(fh)
    from common.mapping_store import overlay_shared_config, tc_class_index_map

    config = overlay_shared_config(config, header_source="etc")
    # E05's class indexes are edited in Website → Config → TC class index.
    # Load them directly so a missing/stale local JSON key cannot hide DB data.
    database_map = tc_class_index_map()
    if database_map:
        config["tc_class_index_map"] = database_map
    return config


def load_scrape_config(path: Path = CONFIG_JSON) -> dict:
    """IHMCL scrape settings: Website/backend/.env wins over e5_config.json."""
    return load_selenium_scrape_config(
        load_config(path).get("scrape") or {},
        program="E5",
    )


def normalize_value_key(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip().lower()
    # Match the mapping-config normalizer: slash, hyphen, underscore, and
    # whitespace are equivalent separators (e.g. "Car/Jeep/Van" vs
    # "Car Jeep Van").
    text = re.sub(r"[\s_\-/]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text in {"", "nan", "none", "nat"}:
        return ""
    return text


def build_tc_class_index_lookup(raw_map: dict) -> dict[str, int]:
    lookup: dict[str, int] = {}
    for idx_raw, names in (raw_map or {}).items():
        idx = int(idx_raw)
        for name in names or []:
            key = normalize_value_key(name)
            if key:
                lookup[key] = idx
    if not lookup:
        raise RuntimeError(
            "TC class index mappings are empty in the database config. "
            "Add aliases under Website → Config → TC class index."
        )
    return lookup


def parse_rate_cutover_date(config: dict) -> date:
    raw = str(config.get("rate_cutover_date") or "2026-05-01").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid rate_cutover_date in config: {raw!r}") from exc


def select_plaza_rates_book(txn_d: date, cutover: date) -> dict:
    if UPLOADED_RATE_BOOK is not None:
        return UPLOADED_RATE_BOOK
    if txn_d < cutover:
        book = PLAZA_RATES
    else:
        book = Plaza_Rates_Apr26_onwards
    return book.get(ENTITY_NAME) or book.get(ENTITY_NAME.lower())


def lookup_single_rate(rates_book: dict | None, class_index: int) -> float:
    single = rates_book.get("single") if isinstance(rates_book, dict) else None
    if not isinstance(single, dict):
        source = f"uploaded rates workbook {RATES_FILE!r}" if RATES_FILE else f"entity {ENTITY_NAME!r}"
        raise RuntimeError(f"No 'single' rates for {source}")
    if class_index not in single:
        raise RuntimeError(f"No single rate for class index {class_index}")
    return float(single[class_index])


def load_uploaded_rate_book(path: str) -> dict:
    """Load class-indexed single rates from the selected Rates workbook."""
    rates_path = Path(path).expanduser().resolve()
    if not rates_path.is_file():
        raise FileNotFoundError(f"Rates workbook not found: {rates_path}")

    valid_invalid_dir = (
        Path(__file__).resolve().parents[1]
        / "Exemptio query E1-2-3-13-14"
        / "Scripts"
        / "valid_invalid_lookup"
    )
    if str(valid_invalid_dir) not in sys.path:
        sys.path.insert(0, str(valid_invalid_dir))
    from Valid_Invalid_Full_Process import load_rates_from_file
    from valid_invalid_config import UPDATED_JOURNEY_TYPE_SINGLE

    melted = load_rates_from_file(rates_path)
    single_rates = melted[melted["Attribute"] == UPDATED_JOURNEY_TYPE_SINGLE]
    class_to_index = {
        "car": 1,
        "lcv": 2,
        "trk2axle": 3,
        "truck2axle": 3,
        "bus": 3,
        "truck3axle": 4,
        "mav": 5,
        "truck4axle": 5,
        "truck5axle": 5,
        "truck6axle": 5,
        "osv": 6,
        "truck7axle": 6,
        "oversizedvehicle": 6,
    }
    rates: dict[int, float] = {}
    for _, row in single_rates.iterrows():
        tc_class = re.sub(r"[^a-z0-9]", "", str(row["TC Class"]).casefold())
        index = class_to_index.get(tc_class)
        if index is not None:
            rates.setdefault(index, float(row["value"]))

    missing = sorted(set(range(1, 7)) - set(rates))
    if missing:
        raise ValueError(
            "Rates workbook is missing single rates for E05 class index(es): "
            + ", ".join(map(str, missing))
        )
    return {"single": rates}


def add_exception_values(
    df: pd.DataFrame,
    *,
    npci_col: str,
    correct_col: str,
    date_col: str | None,
    index_lookup: dict[str, int],
    cutover: date,
    sheet_label: str,
    ) -> pd.DataFrame:
    """
    NPCI_class_index / Correct_class_index from tc_class_index_map.
    Exception Value = Correct single rate − NPCI single rate.
    """
    out = df.copy()
    unknown: set[str] = set()
    npci_indexes: list[int | None] = []
    correct_indexes: list[int | None] = []
    values: list[float | None] = []

    if date_col and date_col in out.columns:
        programs = Path(__file__).resolve().parents[1]
        if str(programs) not in sys.path:
            sys.path.insert(0, str(programs))
        from common.date_order import series_dayfirst

        dates = pd.to_datetime(
            out[date_col],
            errors="coerce",
            dayfirst=series_dayfirst(out[date_col].tolist(), default=True),
        )
    else:
        dates = pd.Series([pd.NaT] * len(out))

    for npci_raw, correct_raw, ts in zip(
        out[npci_col].tolist(),
        out[correct_col].tolist(),
        dates.tolist(),
    ):
        npci_key = normalize_value_key(npci_raw)
        correct_key = normalize_value_key(correct_raw)
        npci_idx = index_lookup.get(npci_key) if npci_key else None
        correct_idx = index_lookup.get(correct_key) if correct_key else None

        if npci_key and npci_idx is None:
            unknown.add(str(npci_raw).strip())
        if correct_key and correct_idx is None:
            unknown.add(str(correct_raw).strip())

        npci_indexes.append(npci_idx)
        correct_indexes.append(correct_idx)

        if npci_idx is None or correct_idx is None:
            values.append(None)
            continue
        txn_d = (
            pd.Timestamp(ts).date()
            if ts is not None and not pd.isna(ts)
            else cutover
        )
        book = select_plaza_rates_book(txn_d, cutover)
        gap = lookup_single_rate(book, correct_idx) - lookup_single_rate(book, npci_idx)
        values.append(gap)

    if unknown:
        raise RuntimeError(
            f"[{sheet_label}] Vehicle class(es) not in tc_class_index_map — "
            "add aliases under Website → Config → TC class index: "
            + ", ".join(sorted(repr(v) for v in unknown))
        )

    out["NPCI_class_index"] = npci_indexes
    out["Correct_class_index"] = correct_indexes
    out["Exception Value"] = values
    filled = sum(1 for v in values if v is not None)
    total = sum(float(v or 0) for v in values)
    print(
        f"[{sheet_label}] Exception Value on {filled:,}/{len(out):,} rows "
        f"(Correct rate - NPCI rate), sum={total:,.2f}"
    )
    return out


def normalize_key(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip().upper()
    if text in {"", "NAN", "NONE", "NAT"}:
        return ""
    return re.sub(r"[^A-Z0-9]", "", text)


def resolve_column(df: pd.DataFrame, preferred: str, aliases: list[str]) -> str:
    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    for name in aliases:
        text = str(name).strip()
        if text and text not in candidates:
            candidates.append(text)
    from common.header_match import normalize_header_match

    lookup = {
        normalize_header_match(c): c
        for c in df.columns
        if normalize_header_match(c)
    }
    for name in candidates:
        hit = lookup.get(normalize_header_match(name))
        if hit is not None:
            return hit
    raise KeyError(
        "Header keyword not found: "
        + ", ".join(repr(c) for c in candidates)
        + f". Available columns: {list(df.columns)}. "
        "Job stopped — no column mapping is applied."
    )


def load_input(path: Path) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    else:
        df = pd.read_excel(path, dtype=str)
    df.columns = [str(c).replace("\n", " ").strip() for c in df.columns]
    return df.dropna(how="all").reset_index(drop=True)


def split_by_charged_class(
    df: pd.DataFrame,
    charged_col: str,
    upto_classes: list[str],
    ) -> tuple[pd.DataFrame, pd.DataFrame]:
    allowed = {normalize_key(v) for v in upto_classes if normalize_key(v)}
    keys = df[charged_col].map(normalize_key)
    upto = df.loc[keys.isin(allowed)].copy().reset_index(drop=True)
    above = df.loc[~keys.isin(allowed)].copy().reset_index(drop=True)
    # Blank charged class stays on the 2-axel sheet so it is still reviewed.
    print(
        f"Split on {charged_col!r}: "
        f"{SHEET_UPTO_LCV}={len(upto):,} "
        f"({', '.join(upto_classes)}); "
        f"{SHEET_TWO_AXLE}={len(above):,}"
    )
    return upto, above


def unique_vehicle_frame(df: pd.DataFrame, vehicle_col: str) -> pd.DataFrame:
    work = df[[vehicle_col]].copy()
    work["_key"] = work[vehicle_col].map(normalize_key)
    work = (
        work.loc[work["_key"].ne("")]
        .drop_duplicates(subset=["_key"], keep="first")
        .drop(columns=["_key"])
        .reset_index(drop=True)
    )
    return work


def load_ihmcl_file(path: Path) -> pd.DataFrame:
    scraped = load_input(path)
    try:
        resolve_column(
            scraped,
            "Vehicle Number",
            ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
        )
        resolve_column(
            scraped,
            "Mapper Vehicle Class",
            [
                "Mapper Vehicle Class",
                "IHMCL Mapper Vehicle Class",
                "Mapper Class",
                "Mapper VC",
            ],
        )
    except KeyError as exc:
        raise RuntimeError(str(exc)) from exc
    return scraped


def load_ihmcl_cache(cache_dir: Path) -> pd.DataFrame:
    if not cache_dir.is_dir():
        return pd.DataFrame()
    files = sorted(
        path
        for path in cache_dir.iterdir()
        if path.is_file() and path.suffix.lower() in {".csv", ".xlsx", ".xls"}
    )
    frames = [load_ihmcl_file(path) for path in files]
    if not frames:
        return pd.DataFrame()
    cached = pd.concat(frames, ignore_index=True, sort=False)
    scrape_vehicle_col = resolve_column(
        cached,
        "Vehicle Number",
        ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
    )
    cached["_cache_vehicle_key"] = cached[scrape_vehicle_col].map(normalize_key)
    cached = cached.loc[cached["_cache_vehicle_key"].ne("")]
    return cached.drop(columns=["_cache_vehicle_key"]).reset_index(drop=True)


def load_checkpointed_ihmcl_vehicle_keys(cache_dir: Path | None) -> set[str]:
    """Return keys in published checkpoints and completed session workbooks."""
    if cache_dir is None or not cache_dir.is_dir():
        return set()
    keys: set[str] = set()
    checkpoint_files = list(cache_dir.glob("ihmcl_checkpoint_published_*.xlsx"))
    for path in sorted(set(checkpoint_files)):
        try:
            frame = load_ihmcl_file(path)
            vehicle_col = resolve_column(
                frame,
                "Vehicle Number",
                ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
            )
            keys.update(
                key
                for key in frame[vehicle_col].map(normalize_key)
                if key
            )
        except Exception as exc:  # noqa: BLE001 - keep the completed scrape running
            print(
                f"WARNING: Could not read published IHMCL checkpoint "
                f"{path.name}: {type(exc).__name__}: {exc}"
            )
    return keys


def combine_ihmcl_frames(*frames: pd.DataFrame) -> pd.DataFrame:
    non_empty = [frame for frame in frames if frame is not None and not frame.empty]
    if not non_empty:
        return pd.DataFrame()
    return pd.concat(non_empty, ignore_index=True, sort=False)


def missing_ihmcl_vehicles(
    requested: pd.DataFrame,
    vehicle_col: str,
    available: pd.DataFrame,
) -> pd.DataFrame:
    if available is None or available.empty:
        return requested.copy()
    available_vehicle_col = resolve_column(
        available,
        "Vehicle Number",
        ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
    )
    known = set(available[available_vehicle_col].map(normalize_key))
    requested_keys = requested[vehicle_col].map(normalize_key)
    return requested.loc[~requested_keys.isin(known)].reset_index(drop=True)


def class_index_for(value, index_lookup: dict[str, int]) -> int | None:
    key = normalize_value_key(value)
    if not key:
        return None
    return index_lookup.get(key)


def indexes_match(left_class: str, right_class: str, index_lookup: dict[str, int]) -> bool:
    """True when both labels resolve to the same tc_class_index_map index."""
    left_idx = class_index_for(left_class, index_lookup)
    right_idx = class_index_for(right_class, index_lookup)
    if left_idx is None or right_idx is None:
        return False
    return left_idx == right_idx


def scrape_legacy(vehicle_df: pd.DataFrame, vehicle_col: str, scrape_cfg: dict) -> pd.DataFrame:
    """IHMCL scrape via IHMCL_bot.py (USE_SELENIUM=False)."""
    from IHMCL_bot import scrape_ihmcl_for_dataframe

    print(f"Legacy scrape (IHMCL_bot): {len(vehicle_df)} unique VRN(s)")
    return scrape_ihmcl_for_dataframe(
        vehicle_df,
        vehicle_column_names=[vehicle_col, *VEHICLE_COLUMN_ALIASES],
        mobile_number=scrape_cfg.get("mobile_number", "9999999999"),
        plaza_name=scrape_cfg.get("plaza_name", "Phulwaria Toll Plaza"),
    )


def scrape_selenium_local(
    vehicle_df: pd.DataFrame,
    vehicle_col: str,
    scrape_cfg: dict,
) -> pd.DataFrame:
    """IHMCL scrape via local Selenium Chrome (USE_SELENIUM=True, grid off)."""
    from IHMCL_bot_selenium import scrape_ihmcl_for_dataframe

    print(f"Selenium local scrape: {len(vehicle_df)} unique VRN(s)")
    return scrape_ihmcl_for_dataframe(
        vehicle_df,
        vehicle_column_names=[vehicle_col, *VEHICLE_COLUMN_ALIASES],
        mobile_number=scrape_cfg.get("mobile_number", "9999999999"),
        plaza_name=scrape_cfg.get("plaza_name", "Phulwaria Toll Plaza"),
        remote_url=None,
        headless=bool(scrape_cfg.get("headless", False)),
    )


def scrape_via_grid(
    vehicle_df: pd.DataFrame,
    vehicle_col: str,
    scrape_cfg: dict,
) -> pd.DataFrame:
    from IHMCL_bot_selenium import scrape_ihmcl_for_dataframe
    from selenium_grid_manager import (
        assert_grid_ready,
        split_dataframe,
        start_managed_nodes,
        stop_managed_nodes,
        wait_for_grid_ready,
    )

    remote_url = scrape_cfg.get("selenium_remote_url", "http://localhost:4444/wd/hub")
    max_nodes = max(1, int(scrape_cfg.get("max_nodes", 3)))
    max_concurrency = max(
        1,
        int(scrape_cfg.get("max_concurrency", scrape_cfg.get("max_nodes", 3))),
    )
    headless = bool(scrape_cfg.get("headless", False))
    auto_manage = bool(scrape_cfg.get("auto_manage_nodes", False))
    mobile = scrape_cfg.get("mobile_number", "9999999999")
    plaza = scrape_cfg.get("plaza_name", "Phulwaria Toll Plaza")
    hub_name = str(scrape_cfg.get("selenium_hub_container") or "selenium-hub")
    network = str(scrape_cfg.get("selenium_network") or "selenium-grid")
    node_image = str(
        scrape_cfg.get("selenium_node_image") or "selenium/node-chrome:latest"
    )

    chunks = split_dataframe(vehicle_df, max_nodes * max_concurrency)
    if not chunks:
        return pd.DataFrame()

    # One browser session per chunk. Each node accepts max_concurrency sessions,
    # so 10 nodes × 5 sessions = 50 browsers.
    total_sessions = max_nodes * max_concurrency
    workers = min(len(chunks), total_sessions)
    print(
        f"Grid scrape: {len(vehicle_df)} VRN(s) in {len(chunks)} chunk(s), "
        f"sessions={workers} ({max_nodes} nodes × {max_concurrency} each), "
        f"headless={headless}, auto_manage={auto_manage} → {remote_url}"
    )

    managed_nodes: list[str] = []
    results: list[pd.DataFrame] = []
    failures: list[tuple[int, pd.DataFrame, str]] = []

    try:
        if auto_manage:
            managed_nodes = start_managed_nodes(
                max_nodes,
                hub_name=hub_name,
                network=network,
                node_image=node_image,
                max_sessions=max_concurrency,
            )
            wait_for_grid_ready(
                remote_url,
                timeout_seconds=max(180, 25 * max_nodes),
                min_nodes=max_nodes,
            )
        else:
            assert_grid_ready(remote_url)

        def _run_chunk(chunk_df: pd.DataFrame, chunk_id: int) -> pd.DataFrame:
            print(f"[Chunk {chunk_id}] {len(chunk_df)} vehicle(s)")
            out = scrape_ihmcl_for_dataframe(
                chunk_df,
                vehicle_column_names=[vehicle_col, *VEHICLE_COLUMN_ALIASES],
                mobile_number=mobile,
                plaza_name=plaza,
                remote_url=remote_url,
                headless=headless,
            )
            if out is None:
                return pd.DataFrame()
            out = out.copy()
            out["source_chunk"] = chunk_id
            return out

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(_run_chunk, chunk, idx): idx
                for idx, chunk in enumerate(chunks, start=1)
            }
            for future in as_completed(futures):
                chunk_id = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:  # noqa: BLE001
                    failed_chunk = chunks[chunk_id - 1]
                    failures.append((chunk_id, failed_chunk, str(exc)))
                    print(f"[Chunk {chunk_id}] Failed: {exc}")

        if failures:
            failed_ids = [chunk_id for chunk_id, _, _ in failures]
            retry_df = pd.concat(
                [chunk_df for _, chunk_df, _ in failures],
                ignore_index=True,
            )
            try:
                fallback_attempts = max(
                    0, int(os.getenv("SCRAPE_FAILED_CHUNK_RETRIES", "5"))
                )
            except ValueError:
                fallback_attempts = 5

            print(
                f"[Fallback] Re-queuing {len(failed_ids)} failed chunk(s) "
                f"({len(retry_df)} vehicle row(s), chunk IDs={failed_ids}) "
                f"through one Grid worker (new sessions routed by the Grid hub); "
                f"fallback attempts={fallback_attempts}.",
                flush=True,
            )
            fallback_error = None
            for attempt in range(1, fallback_attempts + 1):
                delay_seconds = min(30, 10 * attempt)
                print(
                    f"[Fallback] Attempt {attempt}/{fallback_attempts} "
                    f"starts in {delay_seconds}s.",
                    flush=True,
                )
                time.sleep(delay_seconds)
                try:
                    fallback_result = _run_chunk(retry_df, -attempt)
                    results.append(fallback_result)
                    failures.clear()
                    print(
                        f"[Fallback] Recovered failed chunks {failed_ids} "
                        f"in one session ({len(retry_df)} vehicle row(s)).",
                        flush=True,
                    )
                    break
                except Exception as exc:  # noqa: BLE001
                    fallback_error = exc
                    print(
                        f"[Fallback] Attempt {attempt}/{fallback_attempts} "
                        f"failed: {type(exc).__name__}: {exc}",
                        flush=True,
                    )

            if failures:
                initial_error = failures[0][2]
                raise RuntimeError(
                    f"IHMCL scraping could not recover failed Grid chunk(s) "
                    f"{failed_ids} after {fallback_attempts} single-worker "
                    f"fallback attempt(s). Last fallback error: "
                    f"{type(fallback_error).__name__}: {fallback_error}. "
                    f"First original chunk error: {initial_error}"
                ) from fallback_error
    finally:
        if managed_nodes:
            stop_managed_nodes(managed_nodes)

    frames = [f for f in results if f is not None and not f.empty]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True).drop_duplicates().reset_index(drop=True)


def scrape_vehicles(
    vehicle_df: pd.DataFrame,
    vehicle_col: str,
    scrape_cfg: dict,
) -> pd.DataFrame:
    """Dispatch IHMCL scrape based on USE_SELENIUM / USE_SELENIUM_GRID."""
    count = 0 if vehicle_df is None else len(vehicle_df)
    print("=" * 60, flush=True)
    print(f"VEHICLES TO SCRAPE: {count:,} unique VRN(s) (E5 IHMCL)", flush=True)
    print("=" * 60, flush=True)
    if not USE_SELENIUM:
        return scrape_legacy(vehicle_df, vehicle_col, scrape_cfg)
    from ocr_module import validate_ocr_runtime

    print(validate_ocr_runtime(), flush=True)
    if USE_SELENIUM_GRID:
        return scrape_via_grid(vehicle_df, vehicle_col, scrape_cfg)
    return scrape_selenium_local(vehicle_df, vehicle_col, scrape_cfg)


def mark_matches(
    above_df: pd.DataFrame,
    scraped_df: pd.DataFrame,
    vehicle_col: str,
    correct_col: str,
    index_lookup: dict[str, int],
) -> pd.DataFrame:
    """
    Keep every 2-axel row; set Matched=yes when Correct Vehicle Class and
    IHMCL Mapper Vehicle Class share the same tc_class_index_map index.
    """
    out = above_df.copy()
    out["Matched"] = ""
    out["ihmcl_vehicle_number"] = ""
    out["ihmcl_mapper_vehicle_class"] = ""
    out["ihmcl_mapper_class_index"] = None

    if scraped_df is None or scraped_df.empty:
        print("No scraped rows — Matched left blank.")
        return out

    sc_veh = resolve_column(
        scraped_df,
        "Vehicle Number",
        ["Vehicle Number", "Veh Reg No.", "Veh Reg No", vehicle_col],
    )
    sc_cls = resolve_column(
        scraped_df,
        "Mapper Vehicle Class",
        ["Mapper Vehicle Class", "Mapper VC", "Mapper Class"],
    )

    left = out.copy()
    left["_join_key"] = left[vehicle_col].map(normalize_key)
    right = scraped_df.copy()
    right["_join_key"] = right[sc_veh].map(normalize_key)
    right = right[right["_join_key"].ne("")]

    scrape_keep = (
        right[["_join_key", sc_veh, sc_cls]]
        .rename(
            columns={
                sc_veh: "ihmcl_vehicle_number",
                sc_cls: "ihmcl_mapper_vehicle_class",
            }
        )
        .drop_duplicates(subset=["_join_key"], keep="first")
    )
    merged = left.drop(
        columns=[
            "ihmcl_vehicle_number",
            "ihmcl_mapper_vehicle_class",
            "ihmcl_mapper_class_index",
        ],
        errors="ignore",
    ).merge(scrape_keep, on="_join_key", how="left")

    unknown_mapper: set[str] = set()
    mapper_indexes: list[int | None] = []
    matched_flags: list[str] = []
    for correct_raw, mapper_raw in zip(
        merged[correct_col].tolist(),
        merged["ihmcl_mapper_vehicle_class"].tolist(),
    ):
        mapper_text = "" if mapper_raw is None or (isinstance(mapper_raw, float) and pd.isna(mapper_raw)) else str(mapper_raw).strip()
        mapper_idx = class_index_for(mapper_text, index_lookup) if mapper_text else None
        if mapper_text and mapper_idx is None:
            unknown_mapper.add(mapper_text)
        mapper_indexes.append(mapper_idx)
        matched_flags.append(
            "yes"
            if indexes_match(correct_raw, mapper_text, index_lookup)
            else ""
        )

    if unknown_mapper:
        raise RuntimeError(
            "IHMCL Mapper Vehicle Class value(s) not in tc_class_index_map — "
            "add aliases under Website → Config → TC class index: "
            + ", ".join(sorted(repr(v) for v in unknown_mapper))
        )

    merged["Matched"] = matched_flags
    merged["ihmcl_vehicle_number"] = merged["ihmcl_vehicle_number"].fillna("")
    merged["ihmcl_mapper_vehicle_class"] = merged["ihmcl_mapper_vehicle_class"].fillna("")
    merged["ihmcl_mapper_class_index"] = mapper_indexes

    yes_count = int((merged["Matched"] == "yes").sum())
    scraped_join = int(merged["ihmcl_mapper_vehicle_class"].astype(str).str.strip().ne("").sum())
    print(
        f"Class-index compare {correct_col!r} vs IHMCL mapper: "
        f"{scraped_join:,}/{len(merged):,} rows had scrape data; "
        f"Matched=yes on {yes_count:,}"
    )
    return merged.drop(columns=["_join_key"]).reset_index(drop=True)


def save_workbook(
    upto_df: pd.DataFrame,
    above_df: pd.DataFrame,
    output_dir: Path = OUTPUT_DIR,
    *,
    file_name: str | None = None,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_plaza_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", PLAZA_NAME).strip(" ._")
    if not safe_plaza_name:
        safe_plaza_name = re.sub(
            r"[^A-Za-z0-9._-]+", "_", str(PLAZA_IDENTIFIER or "plaza")
        ).strip("._") or "plaza"
    path = output_dir / (
        file_name or f"{safe_plaza_name}_invalid_lookup_{stamp}.xlsx"
    )
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        upto_df.to_excel(writer, sheet_name=SHEET_UPTO_LCV, index=False)
        above_df.to_excel(writer, sheet_name=SHEET_TWO_AXLE, index=False)
    return path


def filter_two_axle_for_upload(above_df: pd.DataFrame) -> pd.DataFrame:
    """Keep only Matched=yes on 2-axel sheet (drop empty / No / other)."""
    if above_df is None or above_df.empty:
        return pd.DataFrame() if above_df is None else above_df.copy()
    work = above_df.copy()
    if "Matched" not in work.columns:
        print(
            f"WARNING: no Matched column on {SHEET_TWO_AXLE!r} — "
            "upload sheet will be empty."
        )
        return work.iloc[0:0].copy()
    matched = work["Matched"].astype(str).str.strip().str.casefold()
    # Treat literal "nan" / "none" / "nat" from empty cells as unmatched.
    emptyish = matched.isin({"", "nan", "none", "nat", "null", "na"})
    keep = matched.isin(MATCHED_YES) & ~emptyish
    filtered = work.loc[keep].reset_index(drop=True)
    print(
        f"S3 prep {SHEET_TWO_AXLE}: kept {len(filtered):,}/{len(work):,} "
        "rows with Matched=yes (removed empty/No)."
    )
    return filtered


def resolve_plaza_id(config: dict) -> str:
    plaza_id = str(PLAZA_IDENTIFIER or "").strip()
    if not plaza_id:
        plaza_id = str((config.get("plaza_identifier") or "")).strip()
    if not plaza_id:
        raise RuntimeError(
            "PLAZA_IDENTIFIER is required for DB/S3. "
            "Set it at the top of Main_E5.py "
            "(or plaza_identifier in e5_config.json)."
        )
    return plaza_id


def input_month_periods(frame: pd.DataFrame, date_col: str | None) -> list[tuple[int, int]]:
    """Find all input months, detecting day/month order separately per file.

    Unambiguous numeric dates override the file-level guess row by row: a first
    component above 12 is a day, while a second component above 12 is a month.
    This also tolerates files in the same job using different date conventions.
    """
    candidates: list[tuple[pd.DataFrame, str]] = []
    if E5_DATE_SOURCE_FILE:
        source_path = Path(E5_DATE_SOURCE_FILE)
        source_paths = (
            sorted(
                path
                for path in source_path.iterdir()
                if path.is_file() and path.suffix.lower() in {".csv", ".xlsx", ".xls", ".xlsm"}
            )
            if source_path.is_dir()
            else [source_path]
        )
        for path in source_paths:
            try:
                candidates.append((load_input(path), path.name))
                print(f"Using original lifecycle input for E05 month coverage: {path.name}")
            except Exception as exc:  # noqa: BLE001
                print(f"Could not read E05 lifecycle date source {path}: {exc}")
    candidates.append((frame, "processed E05 input"))

    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import infer_day_first

    numeric_date = re.compile(
        r"^\s*(\d{1,2})([/.-])(\d{1,2})\2(\d{2,4})(?:[ T].*)?\s*$"
    )
    iso_date = re.compile(r"^\s*\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T].*)?\s*$")
    all_periods: set[tuple[int, int]] = set()
    for candidate, source_name in candidates:
        try:
            resolved = resolve_column(candidate, DATE_COLUMN_ALIASES[0], DATE_COLUMN_ALIASES)
        except KeyError:
            continue
        values = candidate[resolved].tolist()
        inferred_day_first = infer_day_first(values)
        file_day_first = True if inferred_day_first is None else inferred_day_first
        periods: set[tuple[int, int]] = set()
        for value in values:
            if value is None or (isinstance(value, float) and pd.isna(value)):
                continue
            if isinstance(value, (pd.Timestamp, datetime, date)):
                parsed = pd.to_datetime(value, errors="coerce")
            else:
                text = str(value).strip()
                if not text or text.casefold() in {"nan", "none", "nat", "null"}:
                    continue
                if iso_date.match(text):
                    parsed = pd.to_datetime(text, errors="coerce", dayfirst=False)
                else:
                    row_day_first = file_day_first
                    match = numeric_date.match(text)
                    if match:
                        first = int(match.group(1))
                        second = int(match.group(3))
                        if first > 12 and second <= 12:
                            row_day_first = True
                        elif second > 12 and first <= 12:
                            row_day_first = False
                    parsed = pd.to_datetime(
                        text, errors="coerce", dayfirst=row_day_first
                    )
            if pd.notna(parsed):
                periods.add((int(parsed.year), int(parsed.month)))
        if periods:
            print(
                f"E05 input months from {source_name} / {resolved!r}: "
                + ", ".join(f"{year}-{month:02d}" for year, month in sorted(periods))
            )
            all_periods.update(periods)
    if all_periods:
        return sorted(all_periods)
    print("No parseable E05 input date months were found.")
    return []


def main() -> int:
    global UPLOADED_RATE_BOOK
    apply_website_env_overrides()
    print("=" * 60)
    print("E5 — Invalid lookup query")
    print(f"INPUT_FILE = {INPUT_FILE}")
    print(f"RATES_FILE = {RATES_FILE!r}")
    if not RATES_FILE:
        print(f"ENTITY_NAME = {ENTITY_NAME!r} (manual server-table mode)")
    print(f"USE_SELENIUM = {USE_SELENIUM}")
    print(f"USE_SELENIUM_GRID = {USE_SELENIUM_GRID}")
    print(f"SKIP_SCRAPE = {SKIP_SCRAPE}")
    print(f"IHMCL_INPUT_FILE = {IHMCL_INPUT_FILE!r}")
    print("=" * 60)

    config = load_config()
    index_lookup = build_tc_class_index_lookup(config.get("tc_class_index_map") or {})
    cutover = parse_rate_cutover_date(config)
    UPLOADED_RATE_BOOK = load_uploaded_rate_book(RATES_FILE) if RATES_FILE else None
    if UPLOADED_RATE_BOOK is None and not ENTITY_NAME:
        raise RuntimeError("Choose a Rates workbook before running E05.")

    try:
        df = load_input(Path(INPUT_FILE))
        charged_aliases = config.get("charged_class_column_aliases") or []
        charged_col = resolve_column(
            df,
            CHARGED_CLASS_COLUMN,
            [CHARGED_CLASS_COLUMN, *charged_aliases],
        )
        correct_col = resolve_column(
            df,
            CORRECT_CLASS_COLUMN,
            [CORRECT_CLASS_COLUMN, "Correct Class", "Correct VC"],
        )
        npci_col = resolve_column(
            df,
            NPCI_CLASS_COLUMN,
            [NPCI_CLASS_COLUMN, "NPCI Class", "NPCI Class Description"],
        )
        vehicle_col = resolve_column(
            df, VEHICLE_COLUMN_ALIASES[0], VEHICLE_COLUMN_ALIASES
        )
    except KeyError as exc:
        raise RuntimeError(str(exc)) from exc
    try:
        date_col = resolve_column(df, DATE_COLUMN_ALIASES[0], DATE_COLUMN_ALIASES)
    except KeyError:
        date_col = None
        print("WARNING: No date column found — using rate cutover book for all rows.")
    print(
        f"Columns: charged={charged_col!r}, npci={npci_col!r}, "
        f"correct={correct_col!r}, vehicle={vehicle_col!r}, date={date_col!r}"
    )
    print(f"Input rows: {len(df):,}")
    source_months = input_month_periods(df, date_col)

    upto_df, above_df = split_by_charged_class(df, charged_col, UPTO_LCV_CLASSES)
    out_dir = Path(MERGED_OUTPUT_HINT)
    out_dir.mkdir(parents=True, exist_ok=True)

    ihmcl_path = Path(str(IHMCL_INPUT_FILE).strip()) if str(IHMCL_INPUT_FILE).strip() else None
    cache_dir_value = os.environ.get("E5_IHMCL_CACHE_DIR", "").strip()
    cache_dir = (
        Path(cache_dir_value).expanduser()
        if cache_dir_value
        else out_dir / "ihmcl_cache"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ["E5_IHMCL_CACHE_DIR"] = str(cache_dir.resolve())
    os.environ["E5_IHMCL_CHECKPOINT_DIR"] = str(
        (cache_dir / "sessions").resolve()
    )
    checkpoint_runtime = None
    local_only = _env_flag("E5_LOCAL_ONLY", False)
    if not local_only and os.getenv("E5_CHECKPOINT_PUBLISHER_MANAGED", "").strip().lower() not in {
        "1", "true", "yes", "on"
    }:
        checkpoint_runtime = _standalone_ihmcl_checkpoint_runtime()
        _download_standalone_ihmcl_scrape_cache(cache_dir, checkpoint_runtime)
    cached_scraped = load_ihmcl_cache(cache_dir)
    uploaded_scraped = pd.DataFrame()
    if ihmcl_path is not None:
        if not ihmcl_path.is_file():
            raise RuntimeError(f"IHMCL input file not found: {ihmcl_path}")
        uploaded_scraped = load_ihmcl_file(ihmcl_path)

    if SKIP_SCRAPE and not ihmcl_path:
        print("SKIP_SCRAPE=True — writing split sheets without IHMCL.")
        above_df = above_df.copy()
        above_df["Matched"] = ""
    elif above_df.empty:
        print("No rows on 2-axel sheet — nothing to scrape.")
        above_df = above_df.copy()
        above_df["Matched"] = ""
    else:
        unique_df = unique_vehicle_frame(above_df, vehicle_col)
        available_scraped = combine_ihmcl_frames(cached_scraped, uploaded_scraped)
        missing_df = missing_ihmcl_vehicles(
            unique_df,
            vehicle_col,
            available_scraped,
        )
        print(
            f"2-axel sheet rows: {len(above_df):,} | "
            f"unique VRNs: {len(unique_df):,} | "
            f"available from IHMCL cache/upload: "
            f"{len(unique_df) - len(missing_df):,} | "
            f"missing VRNs to scrape: {len(missing_df):,}",
            flush=True,
        )
        scrape_mode = resolve_scrape_mode(env_key="E5_SCRAPE_MODE", default="live")
        print(f"E5 scrape mode: {scrape_mode}", flush=True)
        fresh_scraped = pd.DataFrame()
        if not missing_df.empty and scrape_mode == "export":
            export_path = write_vehicles_export(
                missing_df,
                output_dir=out_dir,
                program="E05",
                vehicle_column=vehicle_col,
            )
            return announce_scrape_export_and_exit(export_path)
        if not missing_df.empty and SKIP_SCRAPE:
            raise RuntimeError(
                "IHMCL scraping is disabled, but "
                f"{len(missing_df):,} vehicle(s) are missing from the uploaded "
                "file and recent cache. E05 cannot produce a complete output."
            )
        if not missing_df.empty:
            scrape_cfg = load_scrape_config()
            checkpoint_publisher = (
                None
                if local_only
                else _start_standalone_ihmcl_checkpoint_publisher(
                    cache_dir,
                    checkpoint_runtime,
                )
            )
            try:
                fresh_scraped = scrape_vehicles(missing_df, vehicle_col, scrape_cfg)
                if fresh_scraped is None:
                    raise RuntimeError(
                        "IHMCL scraping returned no result object. E05 stopped before "
                        "writing output."
                    )
                print(f"Newly scraped rows: {len(fresh_scraped):,}")
            finally:
                if checkpoint_publisher is not None:
                    checkpoint_publisher.stop_and_flush(force_partial=True)

        # Only new IHMCL rows are written as cache deltas. The worker stores
        # these in shared S3 and makes them available to future standalone and
        # pipeline E05 jobs.
        prior_keys: set[str] = set()
        if not cached_scraped.empty:
            cached_vehicle_col = resolve_column(
                cached_scraped,
                "Vehicle Number",
                ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
            )
            prior_keys = set(cached_scraped[cached_vehicle_col].map(normalize_key))
        checkpointed_keys = load_checkpointed_ihmcl_vehicle_keys(cache_dir)
        if checkpointed_keys:
            print(
                f"Already checkpointed during this E05 run: "
                f"{len(checkpointed_keys):,} vehicle(s)"
            )
            prior_keys.update(checkpointed_keys)
        cache_delta = combine_ihmcl_frames(uploaded_scraped, fresh_scraped)
        if not cache_delta.empty:
            delta_vehicle_col = resolve_column(
                cache_delta,
                "Vehicle Number",
                ["Vehicle Number", "Veh Reg No.", "Licence Plate No", *VEHICLE_COLUMN_ALIASES],
            )
            cache_delta["_cache_vehicle_key"] = cache_delta[delta_vehicle_col].map(normalize_key)
            cache_delta = cache_delta.loc[
                cache_delta["_cache_vehicle_key"].ne("")
                & ~cache_delta["_cache_vehicle_key"].isin(prior_keys)
            ]
            cache_delta = cache_delta.drop_duplicates(
                subset=["_cache_vehicle_key"],
                keep="last",
            ).drop(columns=["_cache_vehicle_key"])
        if not cache_delta.empty:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            scrape_path = out_dir / f"invalid_lookup_ihmcl_{stamp}.xlsx"
            cache_delta.to_excel(scrape_path, index=False)
            print(f"New IHMCL cache rows saved: {scrape_path}")

        scraped = combine_ihmcl_frames(cached_scraped, uploaded_scraped, fresh_scraped)
        above_df = mark_matches(
            above_df,
            scraped,
            vehicle_col,
            correct_col,
            index_lookup,
        )

    upto_df = add_exception_values(
        upto_df,
        npci_col=npci_col,
        correct_col=correct_col,
        date_col=date_col,
        index_lookup=index_lookup,
        cutover=cutover,
        sheet_label=SHEET_UPTO_LCV,
    )
    above_df = add_exception_values(
        above_df,
        npci_col=npci_col,
        correct_col=correct_col,
        date_col=date_col,
        index_lookup=index_lookup,
        cutover=cutover,
        sheet_label=SHEET_TWO_AXLE,
    )

    out_path = save_workbook(upto_df, above_df, output_dir=out_dir)
    print("=" * 60)
    print(f"Wrote: {out_path}")
    print(f"  {SHEET_UPTO_LCV}: {len(upto_df):,} rows")
    print(f"  {SHEET_TWO_AXLE}: {len(above_df):,} rows")
    if "Matched" in above_df.columns:
        print(f"  Matched=yes: {int((above_df['Matched'] == 'yes').sum()):,}")
    print("=" * 60)

    from invalid_lookup_db_update import (
        aggregate_invalid_lookup_workbook,
        upsert_invalid_lookup_monthly,
    )

    # Monthly totals used for metrics DB (all months) and S3 month-year label.
    monthly = aggregate_invalid_lookup_workbook(
        {SHEET_UPTO_LCV: upto_df, SHEET_TWO_AXLE: above_df}
    )
    if not monthly and upto_df.empty and above_df.empty:
        out_path.unlink(missing_ok=True)
        print("E05 produced no output workbook rows; removed the empty local workbook.")
    output_months = {
        (int(row["year"]), int(row["month"])) for row in monthly
    }
    no_output_months = [period for period in source_months if period not in output_months]
    no_output_rows = [
        {
            "year": year,
            "month": month,
            "total_count": 0,
            "total_amount": Decimal("0"),
            "status": "no_output",
            "notes": "No E05 output rows for this month in the input files",
        }
        for year, month in no_output_months
    ]
    metrics_rows = [*monthly, *no_output_rows]
    if no_output_rows:
        print(
            "E05 input month(s) with no output: "
            + ", ".join(f"{year}-{month:02d}" for year, month in no_output_months)
        )
    dry_run = bool(DB_DRY_RUN) or bool(config.get("db_dry_run", False))

    # No-output periods are audit outcomes and must be recorded even when
    # regular metric publishing is disabled for this run.
    if UPDATE_DB or no_output_rows:
        plaza_id = resolve_plaza_id(config)
        print("-" * 60)
        print(
            f"Updating audit_exception_metrics (exception_type_id=5) "
            f"for {len(metrics_rows)} month(s)…"
        )
        upsert_invalid_lookup_monthly(
            metrics_rows,
            plaza_id,
            exception_type_id=int(EXCEPTION_TYPE_ID),
            dry_run=dry_run,
        )
    else:
        print("UPDATE_DB=False — audit_exception_metrics not updated.")

    if not UPLOAD_OUTPUT_TO_S3:
        print("UPLOAD_OUTPUT_TO_S3=False — output file not uploaded.")
        return 0

    plaza_id = resolve_plaza_id(config)
    if not monthly:
        print("No E05 output rows to publish to S3; no-output months were recorded in audit metrics.")
        return 0
    month_periods = [(int(row["year"]), int(row["month"])) for row in monthly]
    label = month_label_from_periods(month_periods)

    filtered_above = filter_two_axle_for_upload(above_df)
    upload_path = save_workbook(
        upto_df,
        filtered_above,
        file_name=f"invalid_lookup_s3_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
    )
    print("-" * 60)
    print(
        f"Uploading {upload_path.name} to S3 "
        f"(month_label={label!r}, months={len(month_periods)})…"
    )
    upload_exception_output(
        upload_path,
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
        print(f"\nERROR: {exc}")
        sys.exit(1)
