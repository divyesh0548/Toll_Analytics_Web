"""
E6 — Local ETC + permit folder + local VRN → single rates/Loss → DB.

1) Merge ETC Excel/CSV from ETC_INPUT_FOLDER (no download)
2) Remove ETC rows whose Vehicle Class is Car/Jeep (index 1) or tc_class_skip_list
3) Keep discounted-pass rows by Reason = "Discount Local Price"/DISCOUNTRP,
   with MOP or TRC/VRC fallback when Reason is missing or blank
4) Join permit columns from PERMIT_FOLDER and recent shared caches by vehicle
   number; scrape only missing VRNs
5) Keep only rows whose Permit Type is "NATIONAL PERMIT"
6) Merge VRN from VRN_INPUT_FOLDER; attach TC Class
7) Applicable Rate = always single-journey rate for TC Class index; Loss = Rate − settlement
8) Optionally upsert audit_exception_metrics (exception id 6)
9) Optionally upload etc_enriched.xlsx to S3 (month-year from read_datetime)

Run:
  1. Set ENTITY_NAME, ETC_INPUT_FOLDER, VRN_INPUT_FOLDER, PERMIT_FOLDER
  2. python E6_main.py
     or: python E6_main.py mokha <plaza_uuid>
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from e6_db_update import (
    parse_tag_read_datetime,
    update_db_from_dataframe,
    update_db_from_rows,
)
from vehicle_number_utils import normalize_vehicle_number

BASE_DIR = Path(__file__).resolve().parent
E4_DIR = BASE_DIR.parent / "E4"
CONFIG_PATH = BASE_DIR / "e6_config.json"
ETC_DOWNLOAD_MERGE_PATH = E4_DIR / "etc-download-merge.py"
VRN_DOWNLOAD_MERGE_PATH = E4_DIR / "vrn-download-merge.py"
OUTPUT_DIR = BASE_DIR / "output"

if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
from common.s3_output_upload import (  # noqa: E402
    month_label_from_periods,
    upload_exception_output,
)
from common.plaza_entity_map import (  # noqa: E402
    resolve_entity_name as entity_name_from_plaza,
)
from common.selenium_scrape_config import load_selenium_scrape_config  # noqa: E402

PERMIT_FIELDS = ["Permit Type", "Permit/Authorization No", "Permit Validity"]
PERMIT_FILE_EXTENSIONS = {".xlsx", ".xls", ".xlsm", ".csv"}

# Import plaza rates from E4
if str(E4_DIR) not in sys.path:
    sys.path.insert(0, str(E4_DIR))
from common.plaza_rates_loader import PLAZA_RATES, Plaza_Rates_Apr26_onwards  # noqa: E402

# --- Runtime inputs / flags (Website overrides via E6_* env) ---
ENTITY_NAME = "mokha"
RATES_FILE = ""
# Local ETC Excel/CSV folder for the period. Required — ETC is not downloaded.
ETC_INPUT_FOLDER = r"C:/Divyesh/Toll Analytics Dashboard/Exeption Programs/E6/etc_input"
# Local VRN Excel/CSV folder for the same period. Required — VRN is not downloaded.
VRN_INPUT_FOLDER = r"C:/Divyesh/Toll Analytics Dashboard/Exeption Programs/E6/vrn_input"
# Optional folder of permit files for this run only.
# Empty / missing files → permit table, then Parivahan for vehicles not stored.
PERMIT_FOLDER = r"C:/Divyesh/Toll Analytics Dashboard/Exeption Programs/E6/Permit Input"
ETC_OUTPUT_FILE = OUTPUT_DIR / "etc_enriched.xlsx"
# plazas.plaza_identifier — required for metrics DB and S3 upload
PLAZA_IDENTIFIER = ""
EXCEPTION_TYPE_ID = 6
# Date column on etc_enriched.xlsx used for S3 month/year label.
READ_DATETIME_COLUMN = "read_datetime"
# Write monthly Loss totals into audit_exception_metrics.
# Website jobs always pass E6_METRICS_DB_UPDATE=1; default True so metrics are on.
UPDATE_DB = True
DB_DRY_RUN = False
# Upload etc_enriched.xlsx to S3 + audit_exception_output_files row.
UPLOAD_OUTPUT_TO_S3 = True
# Always use single-journey plaza rates (ignore journey type for Loss).
RATE_JOURNEY_KEY = "single"


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def apply_website_env_overrides() -> None:
    """Apply E6_* env from Website job runner."""
    global ENTITY_NAME, RATES_FILE, ETC_INPUT_FOLDER, VRN_INPUT_FOLDER, PERMIT_FOLDER
    global OUTPUT_DIR, ETC_OUTPUT_FILE
    global PLAZA_IDENTIFIER, UPDATE_DB, DB_DRY_RUN, UPLOAD_OUTPUT_TO_S3

    if os.environ.get("E6_ETC_INPUT_FOLDER", "").strip():
        ETC_INPUT_FOLDER = os.environ["E6_ETC_INPUT_FOLDER"].strip()
    if os.environ.get("E6_VRN_INPUT_FOLDER", "").strip():
        VRN_INPUT_FOLDER = os.environ["E6_VRN_INPUT_FOLDER"].strip()
    if "E6_PERMIT_FOLDER" in os.environ:
        PERMIT_FOLDER = os.environ.get("E6_PERMIT_FOLDER", "").strip()
    if os.environ.get("E6_OUTPUT_FILE", "").strip():
        ETC_OUTPUT_FILE = Path(os.environ["E6_OUTPUT_FILE"].strip())
        OUTPUT_DIR = ETC_OUTPUT_FILE.parent
    if os.environ.get("E6_PLAZA_IDENTIFIER", "").strip():
        PLAZA_IDENTIFIER = os.environ["E6_PLAZA_IDENTIFIER"].strip()
    if os.environ.get("E6_ENTITY_NAME", "").strip():
        ENTITY_NAME = os.environ["E6_ENTITY_NAME"].strip()
    if os.environ.get("E6_RATES_FILE", "").strip():
        RATES_FILE = os.environ["E6_RATES_FILE"].strip()
    elif PLAZA_IDENTIFIER and not str(ENTITY_NAME or "").strip():
        mapped = entity_name_from_plaza(PLAZA_IDENTIFIER)
        if mapped:
            ENTITY_NAME = mapped
    if "E6_METRICS_DB_UPDATE" in os.environ:
        UPDATE_DB = _env_flag("E6_METRICS_DB_UPDATE", UPDATE_DB)
    if "E6_UPLOAD_OUTPUT_TO_S3" in os.environ:
        UPLOAD_OUTPUT_TO_S3 = _env_flag("E6_UPLOAD_OUTPUT_TO_S3", UPLOAD_OUTPUT_TO_S3)
    if "E6_DB_DRY_RUN" in os.environ:
        DB_DRY_RUN = _env_flag("E6_DB_DRY_RUN", DB_DRY_RUN)


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Config not found: {path}")
    with path.open(encoding="utf-8") as fh:
        config = json.load(fh)
    from common.mapping_store import alias_list, overlay_shared_config

    config = overlay_shared_config(config, header_source="etc")
    db_tc_aliases = [
        str(value).strip()
        for value in alias_list("column_alias", "tc_class")
        if str(value).strip()
    ]
    if not db_tc_aliases:
        raise RuntimeError(
            "E06 has no TC Class header aliases in the shared database config. "
            "Add the VRN TC Class header under Website Config → Column Headers → TC Class."
        )

    vrn_merge = config.setdefault("vrn_merge", {})
    merge_columns = vrn_merge.setdefault("merge_columns", {})
    # TC Class source headers are managed in shared DB config, never local JSON.
    merge_columns["tc_class"] = db_tc_aliases
    keywords = list(vrn_merge.get("header_keywords") or [])
    seen = {_normalize_header_key(value) for value in keywords}
    for alias in db_tc_aliases:
        key = _normalize_header_key(alias)
        if key and key not in seen:
            keywords.append(alias)
            seen.add(key)
    vrn_merge["header_keywords"] = keywords

    # The E06 output class column is populated from that same DB alias group.
    columns = config.setdefault("columns", {})
    columns["tc_class_aliases"] = db_tc_aliases
    return config


def _normalize_header_cell(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).replace("\n", " ").replace("\r", " ").strip()
    return " ".join(text.split())


def _normalize_header_key(value) -> str:
    from common.header_match import normalize_header_match

    return normalize_header_match(value)


def detect_header_row(
    df_raw: pd.DataFrame,
    keywords: list[str],
    *,
    scan_rows: int,
    min_matches: int,
) -> int:
    """
    Return 0-based row index of the header inside the first `scan_rows` rows.
    A row matches when at least `min_matches` keyword phrases appear as cells
    (case-insensitive, whitespace-normalized).
    """
    keyword_keys = {_normalize_header_key(k) for k in keywords if str(k).strip()}
    if not keyword_keys:
        raise ValueError(
            "header_keywords is empty in e6_config.json — "
            "add ETC header column names to detect the header row."
        )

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

    if best_idx is None or best_score < int(min_matches):
        raise ValueError(
            f"ETC header row not detected (need >= {min_matches} keyword matches; "
            f"best score={best_score})."
        )
    return best_idx


def read_etc_raw(path: Path) -> pd.DataFrame:
    """Load first sheet with no header so we can locate it ourselves."""
    if not path.is_file():
        raise FileNotFoundError(f"ETC input file not found: {path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, header=None, dtype=str, keep_default_na=False)
    return pd.read_excel(path, sheet_name=0, header=None, dtype=str)


def dataframe_from_header(
    df_raw: pd.DataFrame,
    header_idx: int,
) -> tuple[list[str], pd.DataFrame]:
    headers = [_normalize_header_cell(v) for v in df_raw.iloc[header_idx].tolist()]
    while headers and headers[-1] == "":
        headers.pop()
    if not any(headers):
        raise ValueError("Detected ETC header row is empty")

    body = df_raw.iloc[header_idx + 1 :, : len(headers)].copy()
    body.columns = headers
    body = body.dropna(how="all").reset_index(drop=True)
    return headers, body


def load_etc(path: Path, config: dict) -> tuple[pd.DataFrame, int, list[str]]:
    """
    Detect header via keywords, return (dataframe, 0-based header_idx, header names).
    header_idx is kept for later steps that need the original sheet layout.
    """
    keywords = config.get("header_keywords") or []
    scan_rows = int(config.get("header_scan_rows") or 25)
    min_matches = int(config.get("min_header_matches") or 3)

    df_raw = read_etc_raw(path)
    if df_raw.empty:
        raise ValueError(f"ETC file is empty: {path}")

    header_idx = detect_header_row(
        df_raw,
        keywords,
        scan_rows=scan_rows,
        min_matches=min_matches,
    )
    headers, df = dataframe_from_header(df_raw, header_idx)
    print(
        f"ETC header at row {header_idx + 1} "
        f"(0-based index={header_idx}, {len(headers)} columns, {len(df)} data rows)"
    )
    return df, header_idx, headers


def resolve_vehicle_column(df: pd.DataFrame, columns_cfg: dict) -> str:
    preferred = str(columns_cfg.get("etc_vehicle") or "").strip()
    aliases = list(columns_cfg.get("etc_vehicle_aliases") or [])
    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    for name in aliases:
        text = str(name).strip()
        if text and text not in candidates:
            candidates.append(text)

    col_lookup = {_normalize_header_key(c): c for c in df.columns if _normalize_header_key(c)}
    for name in candidates:
        hit = col_lookup.get(_normalize_header_key(name))
        if hit is not None:
            return hit

    raise KeyError(
        "Could not resolve ETC vehicle column from config. "
        f"Tried: {candidates}. Available: {list(df.columns)}"
    )


def resolve_column(df: pd.DataFrame, preferred: str, aliases: list[str]) -> str | None:
    candidates: list[str] = []
    pref = str(preferred or "").strip()
    if pref:
        candidates.append(pref)
    for name in aliases or []:
        text = str(name).strip()
        if text and text not in candidates:
            candidates.append(text)

    col_lookup = {_normalize_header_key(c): c for c in df.columns}
    for name in candidates:
        hit = col_lookup.get(_normalize_header_key(name))
        if hit is not None:
            return hit
    return None


def resolve_entity_name() -> str:
    if RATES_FILE:
        return "uploaded rates workbook"
    if len(sys.argv) >= 2 and str(sys.argv[1]).strip():
        return str(sys.argv[1]).strip()
    name = str(ENTITY_NAME or "").strip()
    if name:
        return name
    name = input("Enter entity_name (submissions.entity_name): ").strip()
    if not name:
        raise RuntimeError("entity_name is required.")
    return name



def resolve_plaza_identifier() -> str:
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


def build_etc_merge_config(e6_config: dict) -> dict:
    """ETC merge config: only the columns required for E6."""
    explicit = e6_config.get("etc_merge")
    if isinstance(explicit, dict) and explicit.get("merge_columns"):
        # Older deployments mapped TRC/VRC into reason and omitted MOP.
        # The shared merger also fills "reason" from unrelated discount fields.
        columns = dict(explicit["merge_columns"])
        columns.pop("reason", None)
        columns["transaction_reason"] = ["Reason"]
        columns.setdefault("mop", ["MOP", "MVC MOP", "SUB MOP", "MOP Description"])
        columns.setdefault("trc_vrc_reason_code", [
            "TRC VRC Reason Code", "TRC/VRC Reason Code", "TRC_VRC_REASON_CODE",
            "TRC-VRC Reason Code", "TRCVRCReasonCode",
        ])
        keywords = list(explicit.get("header_keywords") or e6_config.get("header_keywords") or [])
        for field in ("MOP", "MVC MOP", "TRC VRC Reason Code"):
            if field not in keywords:
                keywords.append(field)
        return {**explicit, "merge_columns": columns, "header_keywords": keywords}

    columns_cfg = e6_config.get("columns") or {}
    return {
        "header_keywords": list(e6_config.get("header_keywords") or []),
        "header_scan_rows": int(e6_config.get("header_scan_rows") or 25),
        "min_header_matches": int(e6_config.get("min_header_matches") or 3),
        "merge_columns": {
            "vehicle_reg_no": list(columns_cfg.get("etc_vehicle_aliases") or []),
            "read_datetime": list(columns_cfg.get("tag_read_datetime_aliases") or []),
            "journey_type": list(columns_cfg.get("journey_type_aliases") or []),
            "net_settlement_amt": list(columns_cfg.get("net_settlement_aliases") or []),
        },
    }


def load_etc_download_merge_module():
    path = ETC_DOWNLOAD_MERGE_PATH
    if not path.is_file():
        raise FileNotFoundError(f"ETC merge script not found: {path}")
    spec = importlib.util.spec_from_file_location("e4_etc_download_merge", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_etc_input_folder() -> Path:
    folder = Path(str(ETC_INPUT_FOLDER or "").strip())
    if not folder.is_absolute():
        folder = BASE_DIR / folder
    if not folder.is_dir():
        raise FileNotFoundError(
            f"ETC_INPUT_FOLDER not found or not a directory: {folder}\n"
            "Place ETC Excel/CSV files there (ETC is not downloaded)."
        )
    return folder


def resolve_vrn_input_folder() -> Path:
    folder = Path(str(VRN_INPUT_FOLDER or "").strip())
    if not folder.is_absolute():
        folder = BASE_DIR / folder
    if not folder.is_dir():
        raise FileNotFoundError(
            f"VRN_INPUT_FOLDER not found or not a directory: {folder}\n"
            "Place VRN Excel/CSV files there (VRN is not downloaded)."
        )
    return folder


def build_excluded_class_keys(config: dict) -> set[str]:
    """
    Classes removed from ETC before rating:
    - all aliases under etc_merge.etc_class_remove_indexes (default index 1 = Car/Jeep)
    - entire tc_class_skip_list
    """
    excluded: set[str] = set()
    index_map = config.get("tc_class_index_map") or {}
    etc_cfg = config.get("etc_merge") or {}
    remove_indexes = etc_cfg.get("etc_class_remove_indexes")
    if remove_indexes is None:
        remove_indexes = ["1"]
    for idx in remove_indexes:
        for name in index_map.get(str(idx), []) or []:
            key = normalize_value_key(name)
            if key:
                excluded.add(key)
    for name in config.get("tc_class_skip_list") or []:
        key = normalize_value_key(name)
        if key:
            excluded.add(key)
    return excluded


def class_matches_excluded(class_key: str, excluded: set[str]) -> bool:
    if not class_key:
        return False
    if class_key in excluded:
        return True
    # Allow "three wheeler" to match "three wheeler freight", etc.
    for ex in excluded:
        if len(ex) < 3:
            continue
        if class_key == ex or class_key.startswith(ex + " ") or f" {ex} " in f" {class_key} ":
            return True
    return False


def filter_etc_by_vehicle_class(df: pd.DataFrame, config: dict) -> pd.DataFrame:
    """Remove Car/Jeep (index 1) and tc_class_skip_list rows using ETC Vehicle Class."""
    if df is None or df.empty:
        raise RuntimeError("ETC merge produced no rows before the vehicle class filter.")
    columns_cfg = config.get("columns") or {}
    class_col = resolve_column(
        df,
        str(columns_cfg.get("etc_vehicle_class") or "vehicle_class"),
        list(columns_cfg.get("etc_vehicle_class_aliases") or [])
        + ["vehicle_class", "Vehicle Class"],
    )
    if not class_col:
        raise RuntimeError(
            "ETC class filter requires Vehicle Class after merge. "
            "Add vehicle_class under etc_merge.merge_columns. "
            f"Available: {list(df.columns)}"
        )

    excluded = build_excluded_class_keys(config)
    before = len(df)
    keys = df[class_col].map(normalize_value_key)
    drop_mask = (
        keys.map(lambda k: class_matches_excluded(k, excluded))
        .fillna(False)
        .astype(bool)
    )
    filtered = df.loc[~drop_mask].reset_index(drop=True)
    removed = int(sum(bool(v) for v in drop_mask.tolist()))
    print(
        f"ETC class filter on {class_col!r}: removed {removed:,} "
        f"Car/Jeep + skip-list rows; kept {len(filtered):,}/{before:,}"
    )
    if filtered.empty:
        raise RuntimeError("ETC class filter removed every row.")
    return filtered


def filter_etc_by_reason(df: pd.DataFrame, config: dict) -> pd.DataFrame:
    """
    Keep discounted-pass ETC rows.

    Use MOP or TRC/VRC when Reason is missing or blank for that row.
    """
    etc_cfg = config.get("etc_merge") or {}
    keep_values = etc_cfg.get("reason_keep_values")
    if keep_values is None:
        keep_values = ["Discount Local Price"]
    keep_set = {
        reason_match_key(v)
        for v in keep_values
        if reason_match_key(v)
    }
    if not keep_set:
        print("ETC Reason filter: reason_keep_values empty — keeping all rows.")
        return df

    before = len(df)

    def find_fallback_column(aliases: tuple[str, ...]) -> str | None:
        normalized_aliases = {
            re.sub(r"[^a-z0-9]", "", str(alias).casefold())
            for alias in aliases
        }
        for candidate in df.columns:
            normalized = re.sub(r"[^a-z0-9]", "", str(candidate).casefold())
            if normalized in normalized_aliases:
                return candidate

        # Some ETC exports use additional suffix/prefix names (for example
        # "MOP Description", "TRC/VRC Reason" or "TRC_VRC_REASON_CODE").
        alias_text = " ".join(str(a).casefold() for a in aliases)
        for candidate in df.columns:
            normalized = re.sub(r"[^a-z0-9]", "", str(candidate).casefold())
            if "mop" in alias_text and "mop" in normalized:
                return candidate
            if (
                ("trc" in alias_text or "vrc" in alias_text or "reasoncode" in alias_text)
                and (
                    ("trc" in normalized and ("vrc" in normalized or "reason" in normalized))
                    or "trcvrc" in normalized
                    or ("vrc" in normalized and "reason" in normalized)
                )
            ):
                return candidate
        return None

    reason_col = find_fallback_column(("Reason", "transaction_reason"))
    reason_label = reason_col or "<missing>"
    reasons = (df[reason_col] if reason_col else pd.Series("", index=df.index))
    reasons = reasons.fillna("").astype(str).str.strip()
    populated = ~reasons.str.casefold().isin({"", "nan", "none", "nat", "<na>"})
    # The fallback belongs to each row. A populated Reason in one row must not
    # disable MOP/TRC-VRC fallback for another blank Reason row.
    fallback = ~populated

    reason_keys = reasons.map(reason_match_key)
    mask = reason_keys.isin(keep_set) | reason_keys.str.startswith("discount")
    mop_col = find_fallback_column(
        ("mop", "MOP", "MVC MOP", "SUB MOP", "MOP_DESCRIPTION",
         "MOP Description", "Payment Type", "PAYMENT_TYPE",
         "Payment Method", "Payment Mode", "Mode of Payment")
    )
    trc_vrc_col = find_fallback_column(
        (
            "trc_vrc_reason_code",
            "TRC VRC Reason Code",
            "Trc Vrc Reason Code",
            "TRC/VRC Reason Code",
            "Trc/Vrc Reason Code",
            "TRC-VRC Reason Code",
            "Trc-Vrc Reason Code",
            "TRC VRC Reason",
            "Trc Vrc Reason",
            "TRCVRC Reason Code",
            "TRCVRCReasonCode",
            "TRC_VRC_REASON_CODE",
            "TRC Reason Code",
            "VRC Reason Code",
        )
    )

    if mop_col is not None:
        mop_keys = df[mop_col].map(reason_match_key)
        mop_keep_keys = {
            reason_match_key(v)
            for v in (etc_cfg.get("mop_keep_values") or [])
            if reason_match_key(v)
        }
        mop_keep_keys.update({
            "localvehiclecommercial",
            "localtariff",
            "localtariffpass",
            "localtariffpasscomm",
            "discountlp",
            "discountmp",
            "discountrp",
        })
        mop_match = (
            mop_keys.isin(mop_keep_keys)
            | mop_keys.str.startswith("discount")
            | (mop_keys.str.contains("local") & mop_keys.str.contains("commercial"))
            | mop_keys.str.contains("tariff")
            | mop_keys.str.contains("local")
            | mop_keys.str.contains("pass")
        )
        mask |= fallback & mop_match
    if trc_vrc_col is not None:
        trc_keys = df[trc_vrc_col].map(reason_match_key)
        trc_keep_keys = {
            reason_match_key(v)
            for v in (etc_cfg.get("trc_vrc_keep_values") or keep_values)
            if reason_match_key(v)
        }
        trc_keep_keys.update({
            "discountrp",
            "discountlp",
            "discountmp",
            "localtariffpass",
            "localtariffpasscomm",
        })
        trc_match = (
            trc_keys.isin(trc_keep_keys)
            | trc_keys.str.startswith("discount")
            | trc_keys.str.contains("tariff")
            | trc_keys.str.contains("local")
        )
        mask |= fallback & trc_match

    filtered = df.loc[mask].reset_index(drop=True)
    print(
        f"ETC Reason/MOP/TRC-VRC filter (Reason={reason_label!r}, MOP={mop_col!r}, "
        f"TRC/VRC={trc_vrc_col!r}; values "
        f"{sorted({str(v).strip() for v in keep_values if str(v).strip()})}): "
        f"kept {len(filtered):,}/{before:,} rows"
    )
    if filtered.empty:
        reason_missing = not populated.any()
        if reason_missing:
            mop_sample = {}
            trc_sample = {}
            if mop_col is not None:
                mop_sample = (
                    df[mop_col].astype(str).str.strip()
                    .replace({"": pd.NA, "nan": pd.NA, "None": pd.NA})
                    .dropna().value_counts().head(15).to_dict()
                )
            if trc_vrc_col is not None:
                trc_sample = (
                    df[trc_vrc_col].astype(str).str.strip()
                    .replace({"": pd.NA, "nan": pd.NA, "None": pd.NA})
                    .dropna().value_counts().head(15).to_dict()
                )
            print(
                "ETC Reason filter: Reason is missing/blank and no configured "
                "MOP/TRC-VRC fallback value matched. Keeping all merged rows "
                "instead of silently dropping Galia/other ETC input. "
                f"Top MOP values: {mop_sample}; Top TRC/VRC values: {trc_sample}"
            )
            return df.reset_index(drop=True)

        sample = {}
        if reason_col is not None:
            sample = (
                df[reason_col]
                .astype(str)
                .str.strip()
                .replace({"": pd.NA, "nan": pd.NA, "None": pd.NA, "NaT": pd.NA})
                .dropna()
                .value_counts()
                .head(15)
                .to_dict()
            )
        raise RuntimeError(
            "ETC Reason filter removed every row. "
            f"Check Reason values vs reason_keep_values={list(keep_values)!r}. "
            f"Top values in {reason_label!r}: {sample}"
        )
    return filtered


_MONTH_NAMES = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _source_name_month_periods(source_name: object) -> set[tuple[int, int]]:
    """Infer unique months from an ETC filename when row-date parsing fails."""
    text = str(source_name or "")
    periods: set[tuple[int, int]] = set()

    for match in re.finditer(
        r"(?<!\d)(20\d{2})[-_/\. ]?(0?[1-9]|1[0-2])(?!\d)",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(1)), int(match.group(2))))

    for match in re.finditer(
        r"(?<!\d)(0?[1-9]|1[0-2])[-_/](20\d{2})(?!\d)",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(2)), int(match.group(1))))

    month_pattern = (
        r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
        r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
        r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    )
    for match in re.finditer(
        rf"(?<![a-z]){month_pattern}[-_/\. ]+(20\d{{2}})(?!\d)",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(2)), _MONTH_NAMES[match.group(1).casefold()]))
    for match in re.finditer(
        rf"(?<!\d)(20\d{{2}})[-_/\. ]+{month_pattern}(?![a-z])",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(1)), _MONTH_NAMES[match.group(2).casefold()]))
    for match in re.finditer(
        rf"(?<![a-z]){month_pattern}(20\d{{2}})(?!\d)",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(2)), _MONTH_NAMES[match.group(1).casefold()]))
    for match in re.finditer(
        rf"(?<!\d)(20\d{{2}}){month_pattern}(?![a-z])",
        text,
        flags=re.IGNORECASE,
    ):
        periods.add((int(match.group(1)), _MONTH_NAMES[match.group(2).casefold()]))

    return periods


def month_periods_from_dataframe(
    frame: pd.DataFrame,
    date_aliases: list[str],
    source_column: str | None = None,
) -> list[tuple[int, int]]:
    """Return the input data's unique (year, month) values from its read date."""
    date_col = resolve_column(frame, "", date_aliases)
    if not date_col:
        raise RuntimeError(
            "Merged ETC input is missing a configured tag read date column. "
            f"Tried {date_aliases!r}; available columns: {list(frame.columns)}"
        )

    if frame.empty:
        return []

    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import series_dayfirst, value_dayfirst

    source_groups = (
        frame.groupby(source_column, dropna=False, sort=False)
        if source_column and source_column in frame.columns
        else [("merged ETC input", frame)]
    )
    periods: set[tuple[int, int]] = set()
    skipped = 0
    for source_name, source_frame in source_groups:
        source_periods: set[tuple[int, int]] = set()
        values = source_frame[date_col].tolist()
        day_first = series_dayfirst(values, default=True)
        # Infer ambiguous numeric dates within each original file. An
        # impossible month (13–31) overrides that convention row by row.
        raw_dates = pd.Series(values, dtype=object)
        unique_dates = raw_dates.drop_duplicates()
        parsed_unique = pd.Series(pd.NaT, index=unique_dates.index, dtype=object)
        date_orders = unique_dates.map(
            lambda value: value_dayfirst(value, default=day_first)
        )
        for order in (True, False):
            order_mask = date_orders.eq(order)
            if not order_mask.any():
                continue
            selected = unique_dates.loc[order_mask]
            try:
                parsed = pd.to_datetime(
                    selected,
                    format="mixed",
                    dayfirst=order,
                    errors="coerce",
                )
            except TypeError:
                # pandas before 2.0 does not support format="mixed".
                parsed = selected.map(
                    lambda value: parse_tag_read_datetime(value, day_first=order)
                )
            needs_fallback = parsed.isna()
            if needs_fallback.any():
                fallback = selected.loc[needs_fallback].map(
                    lambda value: parse_tag_read_datetime(value, day_first=order)
                )
                parsed = parsed.astype(object)
                parsed.loc[needs_fallback] = fallback.map(
                    lambda value: pd.Timestamp(value) if value is not None else pd.NaT
                )
            parsed_unique.loc[order_mask] = parsed
        parsed_by_value = dict(zip(unique_dates.tolist(), parsed_unique.tolist()))
        parsed = pd.to_datetime(raw_dates.map(parsed_by_value), errors="coerce")
        valid = parsed.notna()
        source_periods.update(
            zip(
                parsed.loc[valid].dt.year.astype(int),
                parsed.loc[valid].dt.month.astype(int),
            )
        )
        if not source_periods:
            filename_periods = _source_name_month_periods(source_name)
            if filename_periods:
                source_periods.update(filename_periods)
                print(
                    f"Fallback ETC input months from {source_name!r}: "
                    + ", ".join(
                        f"{year}-{month:02d}"
                        for year, month in sorted(filename_periods)
                    )
                )
        periods.update(source_periods)
        skipped += int((~valid).sum())
        if source_column and source_column in frame.columns:
            print(
                f"ETC input months from {source_name!r}: "
                + ", ".join(
                    f"{year}-{month:02d}"
                    for year, month in sorted(source_periods)
                )
            )
    print(
        f"Input months from {date_col!r}: {len(periods)} unique "
        f"(skipped unreadable: {skipped})"
    )
    return sorted(periods)


def load_etc_from_folder(
    entity_name: str,
    config: dict,
) -> tuple[pd.DataFrame, list[tuple[int, int]], Path]:
    """Merge local ETC Excel/CSV from ETC_INPUT_FOLDER (no DB download)."""
    folder = resolve_etc_input_folder()
    etc_cfg = build_etc_merge_config(config)
    if not etc_cfg.get("merge_columns"):
        raise RuntimeError("e6_config.json etc_merge.merge_columns is empty.")

    etc_mod = load_etc_download_merge_module()
    paths = etc_mod.list_local_etc_files(folder)
    if not paths:
        raise FileNotFoundError(f"No ETC Excel/CSV files found under: {folder}")

    print(f"Local ETC folder: {folder}")
    print(f"Found {len(paths)} ETC file(s)")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    merged_name = f"{etc_mod.safe_part(entity_name)}_local_merged_etc.csv"
    merged_path = etc_mod.merge_etc_files(
        paths,
        etc_cfg,
        OUTPUT_DIR / merged_name,
        source_column="__month_source_file",
    )
    df = pd.read_csv(merged_path, dtype=str, keep_default_na=False)
    print(f"ETC merge columns: {list((etc_cfg.get('merge_columns') or {}).keys())}")
    print(f"Merged ETC rows: {len(df)} | columns: {list(df.columns)}")
    if df.empty:
        raise RuntimeError(
            "Local ETC merge produced no rows. Check the ETC input files and "
            f"configured merge columns: {list((etc_cfg.get('merge_columns') or {}).keys())}"
        )
    columns_cfg = config.get("columns") or {}
    input_date_aliases = [
        str(columns_cfg.get("tag_read_datetime") or READ_DATETIME_COLUMN),
        *list(columns_cfg.get("tag_read_datetime_aliases") or []),
        READ_DATETIME_COLUMN,
    ]
    input_months = month_periods_from_dataframe(
        df,
        input_date_aliases,
        source_column="__month_source_file",
    )
    # The shared merger coalesces other codes into "reason". Keep it separate
    # until import is complete, then restore the existing output column name.
    df.rename(columns={"transaction_reason": "reason"}, inplace=True)
    df = filter_etc_by_reason(df, config)
    df.drop(columns=["__month_source_file"], errors="ignore", inplace=True)
    df = filter_etc_by_vehicle_class(df, config)
    # Persist filtered merge so downstream checks match the pipeline input.
    df.to_csv(merged_path, index=False, encoding="utf-8-sig")
    print(f"Wrote filtered ETC merge: {merged_path}")
    return df, input_months, merged_path


def load_vrn_download_merge_module():
    path = VRN_DOWNLOAD_MERGE_PATH
    if not path.is_file():
        raise FileNotFoundError(f"VRN download script not found: {path}")
    spec = importlib.util.spec_from_file_location("e4_vrn_download_merge", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_vrn_tc_class_lookup(vrn_path: Path) -> dict[str, str]:
    """Map normalized vehicle → first non-empty TC Class from merged VRN CSV."""
    print(f"Loading merged VRN: {vrn_path}")
    vrn_df = pd.read_csv(vrn_path, dtype=str, keep_default_na=False)
    if "vehicle_reg_no" not in vrn_df.columns or "tc_class" not in vrn_df.columns:
        raise RuntimeError(
            "Merged VRN file must contain columns vehicle_reg_no and tc_class"
        )

    lookup: dict[str, str] = {}
    for veh_raw, tc_raw in zip(
        vrn_df["vehicle_reg_no"].tolist(),
        vrn_df["tc_class"].tolist(),
    ):
        veh = normalize_vehicle_number(veh_raw)
        tc = str(tc_raw).strip() if tc_raw is not None else ""
        if not veh or not tc or tc.lower() in {"nan", "none", "nat"}:
            continue
        if veh not in lookup:
            lookup[veh] = tc
    if not lookup:
        raise RuntimeError(
            "No non-empty TC Class values were found in the merged VRN files. "
            "E06 searched the TC Class header aliases stored in the shared database config. "
            "Check the source VRN header and TC Class values."
        )
    print(f"  Distinct vehicles with TC Class in VRN: {len(lookup)}")
    return lookup


def attach_tc_class_from_vrn(
    etc_df: pd.DataFrame,
    vehicle_col: str,
    vrn_lookup: dict[str, str],
    columns_cfg: dict,
) -> pd.DataFrame:
    out_col = str(columns_cfg.get("tc_class_output") or "TC Class").strip() or "TC Class"
    vehs = etc_df[vehicle_col].map(normalize_vehicle_number)
    tc_values = [vrn_lookup.get(v, "") for v in vehs.tolist()]

    result = etc_df.copy()
    result[out_col] = tc_values
    matched = sum(1 for v in tc_values if v)
    print(
        f"TC Class attached via VRN on {vehicle_col!r} → {out_col!r}: "
        f"{matched}/{len(result)} rows matched"
    )
    return result


def enrich_etc_with_vrn_tc_class(
    etc_df: pd.DataFrame,
    vehicle_col: str,
    columns_cfg: dict,
    entity_name: str,
    config: dict,
) -> pd.DataFrame:
    """Merge local VRN from VRN_INPUT_FOLDER and attach TC Class (no download)."""
    folder = resolve_vrn_input_folder()
    vrn_cfg = config.get("vrn_merge") or {}
    if not vrn_cfg.get("merge_columns"):
        raise RuntimeError("e6_config.json vrn_merge.merge_columns is empty.")

    vrn_mod = load_vrn_download_merge_module()
    paths = vrn_mod.list_local_files(folder)
    if not paths:
        raise FileNotFoundError(f"No VRN Excel/CSV files found under: {folder}")

    print(f"Local VRN folder: {folder}")
    print(f"Found {len(paths)} VRN file(s)")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    merged_name = f"{vrn_mod.safe_part(entity_name)}_local_merged_vrn.csv"
    # The shared E4 merger infers date order per input file. It does not expose
    # the former entity-level date_order_for() helper; an empty override lets
    # that inference run, with day-first fallback for ambiguous dates.
    date_order = ""
    print(
        "VRN date order will be detected from each input file "
        "(ambiguous dates default to day-first)."
    )

    vrn_path = vrn_mod.merge_vrn_files(
        paths,
        vrn_cfg,
        OUTPUT_DIR / merged_name,
        date_order,
    )
    print(f"VRN merge columns: {list((vrn_cfg.get('merge_columns') or {}).keys())}")
    print(f"Merged VRN: {vrn_path}")

    vrn_lookup = build_vrn_tc_class_lookup(Path(vrn_path))
    enriched = attach_tc_class_from_vrn(etc_df, vehicle_col, vrn_lookup, columns_cfg)
    class_col = str(columns_cfg.get("tc_class_output") or "TC Class").strip()
    if class_col not in enriched.columns or not enriched[class_col].astype(str).str.strip().ne("").any():
        raise RuntimeError(
            "No ETC vehicle numbers matched VRN rows with TC Class. "
            f"E06 found {len(vrn_lookup):,} VRN class lookup(s), but attached none "
            f"to {len(etc_df):,} ETC rows. Check vehicle-number aliases and values."
        )
    return enriched


def normalize_value_key(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip().lower()
    # Treat /, \, _, - like spaces so CAR\JEEP / car/jeep match car jeep.
    text = re.sub(r"[\s_\-/\\]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text in {"", "nan", "none", "nat"}:
        return ""
    return text


def reason_match_key(value) -> str:
    text = normalize_value_key(value)
    return re.sub(r"[^a-z0-9]", "", text)


def build_name_to_category_lookup(category_map: dict) -> dict[str, str]:
    """
    category_map shape: { "single": ["single", "annualpass"], "return": [...], ... }
    → normalized alias → category key (plaza_rates key).
    """
    lookup: dict[str, str] = {}
    for category, names in (category_map or {}).items():
        cat = str(category).strip().lower()
        if not cat:
            continue
        # category key itself is always accepted
        lookup[normalize_value_key(cat)] = cat
        for name in names or []:
            key = normalize_value_key(name)
            if key:
                lookup[key] = cat
    return lookup


def build_tc_class_index_lookup(raw_map: dict) -> dict[str, int]:
    lookup: dict[str, int] = {}
    list_style = any(isinstance(v, list) for v in (raw_map or {}).values())
    if list_style:
        for idx_raw, names in raw_map.items():
            idx = int(idx_raw)
            for name in names or []:
                key = normalize_value_key(name)
                if key:
                    lookup[key] = idx
    else:
        for name, idx in (raw_map or {}).items():
            key = normalize_value_key(name)
            if key:
                lookup[key] = int(idx)
    if not lookup:
        raise RuntimeError("tc_class_index_map is empty in e6_config.json")
    return lookup


def build_tc_class_skip_set(names: list) -> set[str]:
    return {normalize_value_key(n) for n in (names or []) if normalize_value_key(n)}


def parse_rate_cutover_date(config: dict) -> date:
    raw = str(config.get("rate_cutover_date") or "2026-05-01").strip()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid rate_cutover_date in config: {raw!r}") from exc


def select_plaza_rates_book(read_d: date, cutover: date) -> dict:
    """Return the job's uploaded workbook rates; local maps are not a fallback."""
    from common.uploaded_rates import load_uploaded_rate_book, require_uploaded_rates_file

    return load_uploaded_rate_book(require_uploaded_rates_file(RATES_FILE, "E06"))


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
        book_name = (
            "PLAZA_RATES"
            if rates_book is PLAZA_RATES
            else "Plaza_Rates_Apr26_onwards"
        )
        raise RuntimeError(f"Entity {entity_name!r} not found in plaza rates ({book_name})")

    journey_rates = plaza.get(journey_key) if isinstance(plaza, dict) else None
    if not isinstance(journey_rates, dict):
        raise RuntimeError(
            f"No {journey_key!r} rates for entity {entity_name!r}"
        )
    if class_index not in journey_rates:
        raise RuntimeError(
            f"No {journey_key!r} rate for class index {class_index} "
            f"on entity {entity_name!r}"
        )
    return float(journey_rates[class_index])


def _to_float_or_none(value) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip().replace(",", "")
    if text == "" or text.lower() in {"nan", "none", "nat"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def normalize_journey_types(etc_df: pd.DataFrame, config: dict) -> pd.DataFrame:
    columns_cfg = config.get("columns") or {}
    journey_col = resolve_column(
        etc_df,
        str(columns_cfg.get("journey_type") or ""),
        list(columns_cfg.get("journey_type_aliases") or []),
    )
    if not journey_col:
        raise RuntimeError(
            "Journey Type column not found. "
            f"Available: {list(etc_df.columns)}"
        )

    out_col = (
        str(columns_cfg.get("journey_type_normalized_output") or journey_col).strip()
        or journey_col
    )
    journey_lookup = build_name_to_category_lookup(config.get("journey_type_map") or {})
    if not journey_lookup:
        raise RuntimeError("journey_type_map is empty in e6_config.json")
    exclude_set = build_tc_class_skip_set(config.get("journey_type_exclude") or [])

    normalized: list[str] = []
    unknown: set[str] = set()
    excluded = 0
    for raw in etc_df[journey_col].tolist():
        key = normalize_value_key(raw)
        if not key:
            normalized.append("")
            continue
        if key in exclude_set:
            normalized.append("")
            excluded += 1
            continue
        cat = journey_lookup.get(key)
        if cat is None:
            unknown.add(str(raw).strip())
            normalized.append("")
            continue
        normalized.append(cat)

    if unknown:
        raise RuntimeError(
            "Unknown Journey Type value(s) not in journey_type_map — stopping: "
            + ", ".join(sorted(repr(v) for v in unknown))
        )

    result = etc_df.copy()
    result[out_col] = normalized
    counts = (
        pd.Series(normalized).replace("", pd.NA).dropna().value_counts().to_dict()
    )
    print(
        f"Journey Type normalized on {journey_col!r} → {out_col!r}: {counts}"
        + (f", excluded={excluded}" if excluded else "")
    )
    return result


def resolve_permit_paths() -> list[Path]:
    """
    Return permit Excel/CSV files from PERMIT_FOLDER.
    Empty list when folder is unset/missing/empty → caller scrapes instead.
    """
    raw = str(PERMIT_FOLDER or "").strip()
    if not raw:
        print("PERMIT_FOLDER not set — will scrape permit data.")
        return []
    path = Path(raw)
    if not path.is_absolute():
        path = BASE_DIR / path
    if path.is_file():
        raise RuntimeError(
            f"PERMIT_FOLDER must be a folder, not a file: {path}\n"
            "Put the permit file(s) in a folder and point PERMIT_FOLDER at it."
        )
    if not path.is_dir():
        print(f"Permit folder not found ({path}) — will scrape permit data.")
        return []

    files = sorted(
        p
        for p in path.iterdir()
        if p.is_file()
        and p.suffix.lower() in PERMIT_FILE_EXTENSIONS
        and not p.name.startswith("~$")
    )
    if not files:
        print(f"No permit files in {path} — will scrape permit data.")
        return []
    print(f"Permit folder: {path} ({len(files)} file(s))")
    return files


def unique_vehicle_frame(df: pd.DataFrame, vehicle_col: str) -> pd.DataFrame:
    work = df[[vehicle_col]].copy()
    work["_key"] = work[vehicle_col].map(normalize_vehicle_number)
    return (
        work.loc[work["_key"].ne("")]
        .drop_duplicates(subset=["_key"], keep="first")
        .drop(columns=["_key"])
        .reset_index(drop=True)
    )


def _permit_data_rows(frame: pd.DataFrame, columns_cfg: dict) -> pd.DataFrame:
    """Keep distinct vehicles with at least one useful permit field."""
    if frame is None or frame.empty:
        return pd.DataFrame()
    work = frame.copy()
    work.columns = [_normalize_header_cell(column) for column in work.columns]
    source_vehicle_col = resolve_vehicle_column(work, columns_cfg)
    permit_cols = list(
        dict.fromkeys(
            [
                *PERMIT_FIELDS,
                str(columns_cfg.get("permit_type") or "").strip(),
                str(columns_cfg.get("permit_no") or "").strip(),
                str(columns_cfg.get("permit_validity") or "").strip(),
            ]
        )
    )
    permit_cols = [column for column in permit_cols if column and column in work.columns]
    if not permit_cols:
        return pd.DataFrame()

    useful = pd.Series(False, index=work.index, dtype=bool)
    empty_values = {"", "none", "nan", "null", "na", "nat", "-"}
    for column in permit_cols:
        values = work[column].fillna("").astype(str).str.strip().str.casefold()
        useful |= ~values.isin(empty_values)

    work["_permit_cache_key"] = work[source_vehicle_col].map(normalize_vehicle_number)
    work = work.loc[useful & work["_permit_cache_key"].ne("")]
    return (
        work.drop_duplicates(subset=["_permit_cache_key"], keep="last")
        .drop(columns=["_permit_cache_key"])
        .reset_index(drop=True)
    )


def _permit_vehicle_keys(frame: pd.DataFrame, columns_cfg: dict) -> set[str]:
    useful = _permit_data_rows(frame, columns_cfg)
    if useful.empty:
        return set()
    vehicle_col = resolve_vehicle_column(useful, columns_cfg)
    return {
        key
        for key in useful[vehicle_col].map(normalize_vehicle_number)
        if key
    }


def _canonical_permit_cache_frame(
    frame: pd.DataFrame,
    columns_cfg: dict,
) -> pd.DataFrame:
    """Normalize permit input columns for the shared DB and S3 cache."""
    work = frame.copy()
    work.columns = [_normalize_header_cell(column) for column in work.columns]
    source_vehicle_col = resolve_vehicle_column(work, columns_cfg)
    rename = {}
    if source_vehicle_col != "Veh Reg No":
        rename[source_vehicle_col] = "Veh Reg No"
    for field, config_key in (
        (PERMIT_FIELDS[0], "permit_type"),
        (PERMIT_FIELDS[1], "permit_no"),
        (PERMIT_FIELDS[2], "permit_validity"),
    ):
        configured = str(columns_cfg.get(config_key) or "").strip()
        if field not in work.columns and configured in work.columns:
            rename[configured] = field
    work = work.rename(columns=rename)
    for field in PERMIT_FIELDS:
        if field not in work.columns:
            work[field] = ""
    return work[["Veh Reg No", *PERMIT_FIELDS]]


def _permit_cache_directory() -> Path | None:
    raw = str(os.environ.get("E6_PERMIT_CACHE_DIR") or "").strip()
    return Path(raw).expanduser() if raw else None


def load_permit_cache(cache_dir: Path, config: dict) -> pd.DataFrame:
    """Load downloaded shared permit-cache files from one E6 job workspace."""
    if not cache_dir.is_dir():
        return pd.DataFrame()
    paths = sorted(
        path
        for path in cache_dir.iterdir()
        if path.is_file()
        and path.suffix.lower() in PERMIT_FILE_EXTENSIONS
        and not path.name.startswith(("~$", "permit_scrape_delta_"))
    )
    frames = [load_permit_file(path, config) for path in paths]
    frames = [frame for frame in frames if frame is not None and not frame.empty]
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True, sort=False)


def scrape_permit_for_etc(
    etc_df: pd.DataFrame,
    vehicle_col: str,
    config: dict,
    provided_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """
    Resolve permit rows from the upload and indexed cache workbooks, then scrape misses.
    """
    from web_scrap_for_permit import scrape_vehicle_details_for_permit

    unique_df = unique_vehicle_frame(etc_df, vehicle_col)
    if unique_df.empty:
        print("No vehicle numbers to scrape for permits.")
        return pd.DataFrame()

    needed_keys = {
        normalize_vehicle_number(v)
        for v in unique_df[vehicle_col].tolist()
        if normalize_vehicle_number(v)
    }
    provided_keys = _permit_vehicle_keys(provided_df, config.get("columns") or {})
    s3_hits = pd.DataFrame()
    s3_hit_keys: set[str] = set()
    cache_dir = _permit_cache_directory()
    cache_query_keys = needed_keys - provided_keys
    if cache_dir is not None and cache_query_keys:
        cached = load_permit_cache(cache_dir, config)
        if not cached.empty:
            cache_vehicle_col = resolve_vehicle_column(
                cached,
                config.get("columns") or {},
            )
            cached = _permit_data_rows(cached, config.get("columns") or {})
            if not cached.empty:
                cached["_key"] = cached[cache_vehicle_col].map(
                    normalize_vehicle_number
                )
                s3_hits = (
                    cached.loc[cached["_key"].isin(cache_query_keys)]
                    .drop_duplicates(subset=["_key"], keep="last")
                    .drop(columns=["_key"])
                    .reset_index(drop=True)
                )
                if cache_vehicle_col != vehicle_col:
                    s3_hits = s3_hits.rename(
                        columns={cache_vehicle_col: vehicle_col}
                    )
                s3_hit_keys = _permit_vehicle_keys(
                    s3_hits,
                    config.get("columns") or {},
                )

    hit_keys = provided_keys | s3_hit_keys
    remaining = unique_df.copy()
    remaining["_key"] = remaining[vehicle_col].map(normalize_vehicle_number)
    remaining = (
        remaining.loc[~remaining["_key"].isin(hit_keys)]
        .drop(columns=["_key"])
        .reset_index(drop=True)
    )

    print(
        f"Permit cache hits: {len(hit_keys):,} / {len(needed_keys):,} unique VRN(s); "
        f"to scrape: {len(remaining):,}",
        flush=True,
    )
    print("=" * 60, flush=True)
    print(
        f"VEHICLES TO SCRAPE: {len(remaining):,} unique VRN(s) "
        f"(E6 permit — {len(hit_keys):,} cache hits of {len(needed_keys):,})",
        flush=True,
    )
    print("=" * 60, flush=True)

    scraped = pd.DataFrame()
    if not remaining.empty:
        from common.scrape_export import (
            announce_scrape_export_and_exit,
            resolve_scrape_mode,
            write_vehicles_export,
        )

        scrape_mode = resolve_scrape_mode(env_key="E6_SCRAPE_MODE", default="live")
        print(f"E6 scrape mode: {scrape_mode}", flush=True)
        if scrape_mode == "export":
            export_dir = OUTPUT_DIR
            export_path = write_vehicles_export(
                remaining,
                output_dir=export_dir,
                program="E06",
                vehicle_column=vehicle_col,
            )
            # Stop the whole job so the website marks it failed and offers download.
            raise SystemExit(announce_scrape_export_and_exit(export_path))

        scrape_cfg = load_selenium_scrape_config(
            config.get("scrape") or {},
            program="E6",
        )
        use_grid = bool(scrape_cfg.get("use_grid", False))
        print(
            f"Scraping permits for {len(remaining):,} remaining VRN(s) "
            f"(selenium_grid={use_grid}, "
            f"url={scrape_cfg.get('selenium_remote_url')})…",
            flush=True,
        )
        scraped = scrape_vehicle_details_for_permit(
            remaining,
            use_selenium_grid=use_grid,
            scrape_cfg=scrape_cfg,
            vehicle_column=vehicle_col,
        )
        if scraped is None:
            scraped = pd.DataFrame()
    else:
        print("All VRNs found in uploaded/shared permit caches — scrape skipped.")

    # Live scrape results checkpoint directly to workbook files every five
    # minutes in the scraper. Uploaded permit files are persisted as one file
    # delta here; neither path writes vehicle rows to permit_scrape_cache.
    cache_sources = [
        frame
        for frame in (provided_df,)
        if frame is not None and not frame.empty
    ]
    cache_delta_frames = [
        _permit_data_rows(frame, config.get("columns") or {})
        for frame in cache_sources
    ]
    cache_delta_frames = [
        frame for frame in cache_delta_frames if not frame.empty
    ]
    if cache_delta_frames:
        canonical_frames = [
            _canonical_permit_cache_frame(frame, config.get("columns") or {})
            for frame in cache_delta_frames
        ]
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_delta = pd.concat(
                canonical_frames,
                ignore_index=True,
                sort=False,
            )
            cache_delta["_key"] = cache_delta["Veh Reg No"].map(
                normalize_vehicle_number
            )
            cache_delta = (
                cache_delta.loc[cache_delta["_key"].ne("")]
                .drop_duplicates(subset=["_key"], keep="last")
                .drop(columns=["_key"])
                .reset_index(drop=True)
            )
            delta_path = cache_dir / (
                f"permit_scrape_delta_{datetime.now().strftime('%Y%m%dT%H%M%S')}.xlsx"
            )
            temp_path = delta_path.with_name(f".{delta_path.name}.tmp.xlsx")
            cache_delta.to_excel(temp_path, index=False)
            os.replace(temp_path, delta_path)
            print(
                f"Wrote {len(cache_delta):,} permit cache row(s): {delta_path}",
                flush=True,
            )

    frames = [
        frame
        for frame in (s3_hits, scraped)
        if frame is not None and not frame.empty
    ]
    if not frames:
        return pd.DataFrame()
    if len(frames) == 1:
        return frames[0].reset_index(drop=True)
    return pd.concat(frames, ignore_index=True)


def load_permit_file(path: Path, config: dict) -> pd.DataFrame:
    """Read one permit file. Falls back to header-row detection."""
    columns_cfg = config.get("columns") or {}
    suffix = path.suffix.lower()
    if suffix == ".csv":
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
    else:
        df = pd.read_excel(path, sheet_name=0, dtype=str)
    df.columns = [_normalize_header_cell(column) for column in df.columns]
    try:
        resolve_vehicle_column(df, columns_cfg)
        return df
    except KeyError:
        pass

    keywords = list(config.get("header_keywords") or [])
    keywords.extend(columns_cfg.get("etc_vehicle_aliases") or [])
    keywords.append(str(columns_cfg.get("permit_type") or PERMIT_FIELDS[0]))
    keywords.append(str(columns_cfg.get("permit_no") or PERMIT_FIELDS[1]))
    df_raw = read_etc_raw(path)
    header_idx = detect_header_row(
        df_raw,
        keywords,
        scan_rows=int(config.get("header_scan_rows") or 25),
        min_matches=int(config.get("min_header_matches") or 2),
    )
    _headers, body = dataframe_from_header(df_raw, header_idx)
    print(
        f"Permit header at row {header_idx + 1} in {path.name} "
        f"({len(body):,} data rows)"
    )
    return body


def load_permit_frames(config: dict, paths: list[Path] | None = None) -> pd.DataFrame:
    paths = list(paths) if paths is not None else resolve_permit_paths()
    if not paths:
        return pd.DataFrame()
    frames: list[pd.DataFrame] = []
    for path in paths:
        frame = load_permit_file(path, config)
        print(f"Permit file: {path} ({len(frame):,} rows)")
        frames.append(frame)
    if len(frames) == 1:
        return frames[0]
    combined = pd.concat(frames, ignore_index=True)
    print(f"Combined permit rows from {len(paths)} file(s): {len(combined):,}")
    return combined


def merge_permit_into_etc(
    etc_df: pd.DataFrame,
    scraped_df: pd.DataFrame,
    vehicle_col: str,
    columns_cfg: dict,
) -> pd.DataFrame:
    """Left-join permit fields onto ETC by normalized VRN (all ETC rows kept)."""
    permit_type = columns_cfg.get("permit_type") or PERMIT_FIELDS[0]
    permit_no = columns_cfg.get("permit_no") or PERMIT_FIELDS[1]
    permit_validity = columns_cfg.get("permit_validity") or PERMIT_FIELDS[2]
    permit_cols = [permit_type, permit_no, permit_validity]

    out = etc_df.copy()
    out["_join_key"] = out[vehicle_col].map(normalize_vehicle_number)

    if scraped_df is None or scraped_df.empty:
        for col in permit_cols:
            if col not in out.columns:
                out[col] = ""
        return out.drop(columns=["_join_key"])

    right = scraped_df.copy()
    right.columns = [_normalize_header_cell(column) for column in right.columns]
    try:
        scrape_veh = resolve_vehicle_column(right, columns_cfg)
    except KeyError:
        scrape_veh = None
        for col in right.columns:
            key = str(col).casefold()
            if "veh" in key and ("reg" in key or "no" in key or "number" in key):
                scrape_veh = col
                break
    if scrape_veh is None:
        raise KeyError(
            "Permit file is missing a vehicle column. "
            f"Available: {list(right.columns)}"
        )

    rename_map = {}
    for src, dst in zip(PERMIT_FIELDS, permit_cols):
        if src in right.columns:
            rename_map[src] = dst
        elif dst in right.columns:
            rename_map[dst] = dst
    right = right.rename(columns=rename_map)
    for col in permit_cols:
        if col not in right.columns:
            right[col] = ""

    right["_join_key"] = right[scrape_veh].map(normalize_vehicle_number)
    right = (
        right[right["_join_key"].ne("")]
        .drop_duplicates(subset=["_join_key"], keep="first")[
            ["_join_key", *permit_cols]
        ]
    )

    drop_existing = [c for c in permit_cols if c in out.columns]
    if drop_existing:
        out = out.drop(columns=drop_existing)

    merged = out.merge(right, on="_join_key", how="left").drop(columns=["_join_key"])
    for col in permit_cols:
        merged[col] = merged[col].fillna("")
    return merged


def attach_permit_data(
    etc_df: pd.DataFrame,
    vehicle_col: str,
    columns_cfg: dict,
    config: dict,
) -> pd.DataFrame:
    """
    Join permits onto ETC by vehicle number.
    Combine uploaded/shared cached permits and scrape only missing vehicles.
    """
    paths = resolve_permit_paths()
    provided = (
        _permit_data_rows(
            load_permit_frames(config, paths=paths),
            columns_cfg,
        )
        if paths
        else pd.DataFrame()
    )
    if not provided.empty:
        provided_vehicle_col = resolve_vehicle_column(provided, columns_cfg)
        if provided_vehicle_col != vehicle_col:
            provided = provided.rename(
                columns={provided_vehicle_col: vehicle_col}
            )
    if paths:
        print("Using uploaded permit files alongside recent shared cache data.")
    else:
        print("No PERMIT_FOLDER upload — checking shared permit caches.")
    cached_and_scraped = scrape_permit_for_etc(
        etc_df,
        vehicle_col,
        config,
        provided_df=provided,
    )
    frames = [
        frame
        for frame in (provided, cached_and_scraped)
        if frame is not None and not frame.empty
    ]
    scraped = (
        pd.concat(frames, ignore_index=True, sort=False)
        if frames
        else pd.DataFrame()
    )
    print(f"Permit rows (upload + cache + scrape): {len(scraped):,}")

    enriched = merge_permit_into_etc(etc_df, scraped, vehicle_col, columns_cfg)
    matched = 0
    permit_type = columns_cfg.get("permit_type") or PERMIT_FIELDS[0]
    if permit_type in enriched.columns:
        matched = int(
            enriched[permit_type].fillna("").astype(str).str.strip().ne("").sum()
        )
    print(
        f"Permit fields applied to full ETC: {len(enriched):,} rows retained "
        f"({matched:,} with permit data)."
    )
    return enriched


def filter_etc_by_permit_type(
    df: pd.DataFrame,
    columns_cfg: dict,
    config: dict | None = None,
) -> pd.DataFrame:
    """Keep only rows whose Permit Type is in permit_type_keep_values."""
    columns_cfg = columns_cfg or {}
    config = config or {}
    permit_col = resolve_column(
        df,
        str(columns_cfg.get("permit_type") or PERMIT_FIELDS[0]),
        [PERMIT_FIELDS[0], "Permit Type", "permit_type"],
    )
    if not permit_col:
        raise RuntimeError(
            "Permit Type filter requires a Permit Type column after permit join. "
            f"Available: {list(df.columns)}"
        )

    keep_values = columns_cfg.get("permit_type_keep_values")
    if keep_values is None:
        keep_values = (config.get("columns") or {}).get("permit_type_keep_values")
    if keep_values is None:
        keep_values = ["NATIONAL PERMIT"]
    keep_set = {
        re.sub(r"[^a-z0-9]+", "", str(v).strip().casefold())
        for v in keep_values
        if str(v).strip()
    }
    if not keep_set:
        print("Permit Type filter: keep_values empty — keeping all rows.")
        return df

    before = len(df)
    normalized_values = df[permit_col].map(
        lambda value: re.sub(r"[^a-z0-9]+", "", str(value).strip().casefold())
    )
    mask = normalized_values.isin(keep_set)
    filtered = df.loc[mask].reset_index(drop=True)
    print(
        f"Permit Type filter ({permit_col!r} in "
        f"{sorted({str(v).strip() for v in keep_values if str(v).strip()})}): "
        f"kept {len(filtered):,}/{before:,} rows"
    )
    if filtered.empty:
        print(
            "Permit Type filter matched no rows; recording no-output metrics "
            "for the months found in the ETC input files."
        )
    return filtered


def apply_rates_and_loss(
    etc_df: pd.DataFrame,
    config: dict,
    entity_name: str,
) -> pd.DataFrame:
    """
    Applicable Rate = always single-journey rate for TC Class index.
    Journey Type is ignored for rating.
    """
    columns_cfg = config.get("columns") or {}

    tc_col = resolve_column(
        etc_df,
        str(columns_cfg.get("tc_class_output") or columns_cfg.get("tc_class") or ""),
        list(columns_cfg.get("tc_class_aliases") or []),
    )
    settle_col = resolve_column(
        etc_df,
        str(columns_cfg.get("net_settlement") or ""),
        list(columns_cfg.get("net_settlement_aliases") or []),
    )
    tag_col = resolve_column(
        etc_df,
        str(columns_cfg.get("tag_read_datetime") or ""),
        list(columns_cfg.get("tag_read_datetime_aliases") or []),
    )

    missing = []
    if not tc_col:
        missing.append("TC Class")
    if not settle_col:
        missing.append("Net Settlement Amt")
    if not tag_col:
        missing.append("Tag Read Date Time")
    if missing:
        raise RuntimeError(
            "Cannot compute Applicable Rate / Loss — missing columns: "
            + ", ".join(missing)
        )

    rate_col = (
        str(columns_cfg.get("applicable_rate_output") or "Applicable Rate").strip()
        or "Applicable Rate"
    )
    loss_col = str(columns_cfg.get("loss_output") or "Loss").strip() or "Loss"

    cutover = parse_rate_cutover_date(config)
    tc_lookup = build_tc_class_index_lookup(config.get("tc_class_index_map") or {})
    excluded = build_excluded_class_keys(config)
    journey_cat = str(RATE_JOURNEY_KEY or "single").strip().lower() or "single"

    # Day-first for DD-MM-YYYY (same as metrics) — avoid 01-08 → Jan 8.
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import series_dayfirst

    tag_day_first = series_dayfirst(etc_df[tag_col].tolist(), default=True)
    tag_parsed = etc_df[tag_col].map(
        lambda value: parse_tag_read_datetime(value, day_first=tag_day_first)
    )
    settlements = [_to_float_or_none(v) for v in etc_df[settle_col].tolist()]

    rates: list[float | None] = []
    losses: list[float | None] = []
    rated = 0
    skipped = 0

    for tc_raw, settle, tag_ts in zip(
        etc_df[tc_col].tolist(),
        settlements,
        tag_parsed.tolist(),
    ):
        tc_key = normalize_value_key(tc_raw)
        if class_matches_excluded(tc_key, excluded):
            rates.append(None)
            losses.append(None)
            skipped += 1
            continue

        if not tc_key or tag_ts is None or pd.isna(tag_ts):
            rates.append(None)
            losses.append(None)
            continue

        if tc_key not in tc_lookup:
            raise RuntimeError(
                f"Unknown TC Class {tc_raw!r} (normalized {tc_key!r}) — "
                "not present in tc_class_index_map. Stopping."
            )
        class_index = tc_lookup[tc_key]
        read_d = pd.Timestamp(tag_ts).date()
        rates_book = select_plaza_rates_book(read_d, cutover)
        rate = lookup_journey_rate(entity_name, rates_book, journey_cat, class_index)
        rates.append(rate)
        if settle is None:
            losses.append(None)
        else:
            losses.append(rate - float(settle))
        rated += 1

    result = etc_df.copy()
    result[rate_col] = rates
    result[loss_col] = losses
    nonzero_loss = sum(
        1 for v in losses if v is not None and abs(float(v)) > 1e-9
    )
    print(
        f"Applicable Rate / Loss for entity {entity_name!r} "
        f"(always journey={journey_cat!r}, cutover {cutover.isoformat()}): "
        f"{rated}/{len(result)} rated"
        + (f", skipped TC={skipped}" if skipped else "")
        + f", Loss ≠ 0: {nonzero_loss}"
    )
    return result


def save_etc(df: pd.DataFrame, path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute():
        path = BASE_DIR / path
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_excel(path, index=False)
    return path


def _parse_output_datetime(value) -> pd.Timestamp | None:
    """Parse read_datetime from output (ISO year-first or DD-MM-YYYY)."""
    return parse_tag_read_datetime(value)


def month_periods_from_read_datetime(
    output_path: Path,
    column: str = READ_DATETIME_COLUMN,
) -> list[tuple[int, int]]:
    """
    Unique (year, month) pairs from read_datetime on etc_enriched.xlsx.
    Used for the S3 month_label.
    """
    path = Path(output_path)
    if not path.is_file():
        raise FileNotFoundError(f"Output file not found: {path}")
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xls", ".xlsm"}:
        frame = pd.read_excel(path, dtype=str)
    else:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
    if column not in frame.columns:
        raise RuntimeError(
            f"{path.name} is missing {column!r} for S3 month label. "
            f"Available: {list(frame.columns)}"
        )
    periods: set[tuple[int, int]] = set()
    skipped = 0
    programs = Path(__file__).resolve().parents[1]
    if str(programs) not in sys.path:
        sys.path.insert(0, str(programs))
    from common.date_order import series_dayfirst

    day_first = series_dayfirst(frame[column].tolist(), default=True)
    for raw in frame[column].tolist():
        ts = parse_tag_read_datetime(raw, day_first=day_first)
        if ts is None:
            skipped += 1
            continue
        periods.add((int(ts.year), int(ts.month)))
    print(
        f"S3 months from {column!r}: {len(periods)} unique "
        f"(skipped unreadable: {skipped})"
    )
    if not periods:
        raise RuntimeError(
            f"No parseable {column!r} values in {path.name} — "
            "cannot build S3 month_label."
        )
    return sorted(periods)


def main() -> int:
    apply_website_env_overrides()
    from common.uploaded_rates import require_uploaded_rates_file

    require_uploaded_rates_file(RATES_FILE, "E06")
    print("=" * 60)
    print("E6 — local ETC + permit + VRN + single rates/Loss")
    print(f"ETC_INPUT_FOLDER = {ETC_INPUT_FOLDER!r}")
    print(f"VRN_INPUT_FOLDER = {VRN_INPUT_FOLDER!r}")
    print(f"PERMIT_FOLDER = {PERMIT_FOLDER!r}")
    print(f"UPDATE_DB = {UPDATE_DB}")
    print(f"DB_DRY_RUN = {DB_DRY_RUN}")
    print(f"UPLOAD_OUTPUT_TO_S3 = {UPLOAD_OUTPUT_TO_S3}")
    print("=" * 60)

    config = load_config()
    columns_cfg = config.get("columns") or {}
    entity_name = resolve_entity_name()
    print(f"entity_name: {entity_name}")

    print("-" * 60)
    print("Loading / merging local ETC…")
    etc_df, input_months, merged_etc_path = load_etc_from_folder(
        entity_name,
        config,
    )
    vehicle_col = resolve_vehicle_column(etc_df, columns_cfg)
    print(f"Vehicle column: {vehicle_col}")

    print("-" * 60)
    print("Joining permit data (upload if present, else scrape)…")
    enriched = attach_permit_data(etc_df, vehicle_col, columns_cfg, config)
    enriched = filter_etc_by_permit_type(enriched, columns_cfg, config)

    if enriched.empty:
        if not input_months:
            raise RuntimeError(
                "Permit Type filter removed every row, and no input months could "
                "be read from the ETC files. Cannot record no-output metrics."
            )

        # The merged CSV is an intermediate file. Remove it so the worker's
        # generic output publisher does not mistake it for a job result.
        merged_etc_path.unlink(missing_ok=True)
        Path(ETC_OUTPUT_FILE).unlink(missing_ok=True)
        notes = (
            "No output — no ETC rows matched the configured Permit Type values: "
            f"{list(columns_cfg.get('permit_type_keep_values') or ['NATIONAL PERMIT'])}."
        )
        no_output_rows = [
            {
                "year": year,
                "month": month,
                "total_count": 0,
                "total_amount": 0,
                "status": "empty_filter",
                "notes": notes,
            }
            for year, month in input_months
        ]
        print("No output will be generated for these input months:")
        for year, month in input_months:
            print(f"  {year}-{month:02d}: empty_filter")

        # This is an audit outcome rather than an output-file upload, so
        # persist it even when normal result publishing is disabled.
        plaza_identifier = resolve_plaza_identifier()
        update_db_from_rows(
            no_output_rows,
            plaza_identifier,
            exception_type_id=int(EXCEPTION_TYPE_ID),
            dry_run=bool(DB_DRY_RUN),
        )
        print("E06 completed with no output for all input months.")
        return 0

    print("-" * 60)
    print("Loading / merging local VRN and attaching TC Class…")
    enriched = enrich_etc_with_vrn_tc_class(
        enriched,
        vehicle_col,
        columns_cfg,
        entity_name,
        config,
    )

    print("-" * 60)
    print(f"Applying {RATE_JOURNEY_KEY!r} rates (journey type ignored)…")
    enriched = apply_rates_and_loss(enriched, config, entity_name)

    out_path = save_etc(enriched, Path(ETC_OUTPUT_FILE))
    print(f"Wrote enriched ETC: {out_path}")
    print(f"Rows: {len(enriched)} | Columns: {list(enriched.columns)}")

    plaza_identifier = ""
    if UPDATE_DB or UPLOAD_OUTPUT_TO_S3:
        plaza_identifier = resolve_plaza_identifier()

    dry_run = bool(DB_DRY_RUN)

    if UPDATE_DB:
        print("-" * 60)
        print("Updating audit_exception_metrics (exception_type_id=6)…")
        update_db_from_dataframe(
            enriched,
            plaza_identifier,
            exception_type_id=int(EXCEPTION_TYPE_ID),
            dry_run=dry_run,
            tag_date_aliases=(
                [str(columns_cfg.get("tag_read_datetime") or "")]
                + list(columns_cfg.get("tag_read_datetime_aliases") or [])
            ),
            loss_aliases=[
                str(columns_cfg.get("loss_output") or "Loss"),
                "Loss",
            ],
        )
    else:
        print("UPDATE_DB=False — audit_exception_metrics not updated.")
    output_months = set(
        month_periods_from_dataframe(
            enriched,
            [
                str(columns_cfg.get("tag_read_datetime") or READ_DATETIME_COLUMN),
                *list(columns_cfg.get("tag_read_datetime_aliases") or []),
                READ_DATETIME_COLUMN,
            ],
        )
    )
    no_output_months = [period for period in input_months if period not in output_months]
    if no_output_months:
        no_output_rows = [
            {
                "year": year,
                "month": month,
                "total_count": 0,
                "total_amount": 0,
                "status": "no_output",
                "notes": "No E06 output rows for this month in the input files",
            }
            for year, month in no_output_months
        ]
        print(
            "E06 input month(s) with no output: "
            + ", ".join(f"{year}-{month:02d}" for year, month in no_output_months)
        )
        # Keep no-output audit records even if ordinary E06 metric publishing is
        # disabled. The program uses the shared audit_exception_metrics table.
        update_db_from_rows(
            no_output_rows,
            plaza_identifier or resolve_plaza_identifier(),
            exception_type_id=int(EXCEPTION_TYPE_ID),
            dry_run=dry_run,
        )

    if not UPLOAD_OUTPUT_TO_S3:
        print("UPLOAD_OUTPUT_TO_S3=False — output file not uploaded.")
        return 0

    print("-" * 60)
    print(f"Reading {READ_DATETIME_COLUMN!r} from output for S3 month label…")
    month_periods = month_periods_from_read_datetime(out_path)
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
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(f"\nERROR: {exc}")
        sys.exit(1)
