"""
Merge Concessionaire / Project Vehicle files into one VRN list.

Standalone helper for `Aprooved Exemption (1).py` EXEMPTION_FILE input.

- Takes one INPUT_FOLDER and merges all .xlsx / .xls / .csv files in it
- Scans the first HEADER_SCAN_ROWS rows to locate the VRN header cell
- Detects the vehicle-number column using VRN_COLUMN_ALIASES
- Normalizes that column name to OUTPUT_VRN_COLUMN ("Veh Reg No.")
- Cleans VRN values, drops blanks, de-duplicates, writes one Excel file

Large monthly VRN transaction workbooks (IDR "VEH REG NO") are supported by
reading only the VRN column after the header is found.

IDR / plaza "Project Vehicles" lists often have title rows and no VRN header —
plates sit in a data column. Those are detected by value shape when no header
alias matches.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd

_PORTAL_ROOT = Path(__file__).resolve().parents[2]
if str(_PORTAL_ROOT) not in sys.path:
    sys.path.insert(0, str(_PORTAL_ROOT))

from header_matching import normalize_header_match

# ==========================================
# CONFIG — edit these paths / aliases
# Portal overrides via CONCESSIONAIRE_INPUT_FOLDER / CONCESSIONAIRE_OUTPUT_FILE.
# ==========================================
CONFIG = {
    # Folder containing Concessionaire / Project Vehicle source files
    "INPUT_FOLDER": r"C:\Divyesh\NHIT_File_process\Portal\Scripts\Excempy_Query\Madai Concessionier",
    # Merged output (point Aprooved Exemption EXEMPTION_FILE here)
    "OUTPUT_FILE": r"C:\Divyesh\NHIT_File_process\Portal\Scripts\Excempy_Query\Madai Concessionier\madai_concessionaire_merged.xlsx",
    # Canonical column name expected by Aprooved Exemption CONFIG["VRN_COLUMN"]
    "OUTPUT_VRN_COLUMN": "Veh Reg No.",
    # Scan this many leading rows to find the VRN header cell
    "HEADER_SCAN_ROWS": 10,
    # When no header matches, sample this many rows to find a plate-like column
    "VALUE_DETECT_SCAN_ROWS": 40,
    # Minimum plate-like cells required to accept a header-less column
    "VALUE_DETECT_MIN_HITS": 3,
    # Possible header names in source files (matched after strip/casefold/symbol cleanup)
    "VRN_COLUMN_ALIASES": [
        "VRN",
        "Veh Reg No.",
        "Veh Reg No",
        "VEH REG NO",
        "Veh.Reg No.",
        "Veh.Reg No",
        "Vehicle Reg No",
        "Vehicle Reg. No.",
        "Vehicle Registration Number",
        "Vehicle No",
        "Vehicle No.",
        "Vehicle Number",
        "VehicleNumber",
        "Reg No",
        "Reg. No.",
        "Registration No",
        "Registration Number",
        "Chassis/ Vehicle No",
        "Chassis/Vehicle No",
        "Chassis Vehicle No",
        "TC_VEH_REG_NO",
        "VEH_REG_NO",
        "veh_reg_no",
        "Plate No",
        "Platenumber",
        "Licence Plate No",
        "Licence Plate No.",
    ],
    "SUPPORTED_EXTENSIONS": {".xlsx", ".xls", ".csv"},
}


def _apply_env_overrides() -> None:
    input_folder = os.environ.get("CONCESSIONAIRE_INPUT_FOLDER", "").strip()
    output_file = os.environ.get("CONCESSIONAIRE_OUTPUT_FILE", "").strip()
    if input_folder:
        CONFIG["INPUT_FOLDER"] = input_folder
    if output_file:
        CONFIG["OUTPUT_FILE"] = output_file


def _clean_vrn(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = str(value).strip().upper()
    if not text or text in {"NAN", "NONE", "NULL", "NAT"}:
        return ""
    return "".join(ch for ch in text if ch.isalnum())


def _looks_like_vrn(cleaned: str) -> bool:
    """Heuristic for Indian-style registration plates (letters + digits)."""
    if len(cleaned) < 5 or len(cleaned) > 15:
        return False
    # Serial numbers / years / pure codes are not plates.
    if cleaned.isdigit():
        return False
    has_letter = any(ch.isalpha() for ch in cleaned)
    has_digit = any(ch.isdigit() for ch in cleaned)
    return has_letter and has_digit


def _alias_key_set(aliases) -> set[str]:
    return {normalize_header_match(a) for a in aliases if normalize_header_match(a)}


def _find_vrn_header(raw: pd.DataFrame, aliases, scan_rows: int):
    """
    Scan the first scan_rows rows for a cell matching a VRN alias.

    Returns (header_row_index, vrn_column_index, header_label) or None.
    """
    keys = _alias_key_set(aliases)
    limit = min(scan_rows, len(raw))
    for row_idx in range(limit):
        row = raw.iloc[row_idx].tolist()
        for col_idx, cell in enumerate(row):
            if normalize_header_match(cell) in keys:
                return row_idx, col_idx, str(cell).strip()
    return None


def _detect_vrn_column_by_values(raw: pd.DataFrame) -> tuple[int, int] | None:
    """
    Find a column that contains plate-like values (no header required).

    Returns (first_data_row_index, column_index) or None.
    """
    if raw.empty:
        return None
    min_hits = int(CONFIG.get("VALUE_DETECT_MIN_HITS", 3))
    best: tuple[int, int] | None = None
    best_score = 0
    for col_idx in range(int(raw.shape[1])):
        score = 0
        first_data_row: int | None = None
        for row_idx in range(len(raw)):
            cleaned = _clean_vrn(raw.iat[row_idx, col_idx])
            if not _looks_like_vrn(cleaned):
                continue
            score += 1
            if first_data_row is None:
                first_data_row = row_idx
        if score > best_score and first_data_row is not None:
            best_score = score
            best = (first_data_row, col_idx)
    if best is None or best_score < min_hits:
        return None
    return best


def _list_input_files() -> list[Path]:
    """Return all supported files in INPUT_FOLDER (excludes the output file)."""
    folder = Path(CONFIG["INPUT_FOLDER"]).expanduser().resolve()
    if not folder.is_dir():
        raise FileNotFoundError(f"INPUT_FOLDER not found: {folder}")

    output_resolved = Path(CONFIG["OUTPUT_FILE"]).expanduser().resolve()
    files = []
    for path in sorted(folder.iterdir()):
        if not path.is_file():
            continue
        if path.suffix.lower() not in CONFIG["SUPPORTED_EXTENSIONS"]:
            continue
        if path.name.startswith("~$"):
            continue
        # Do not re-read the merged output file if it already sits in the folder
        if path.resolve() == output_resolved:
            continue
        files.append(path)
    return files


def _read_header_preview(path: Path, scan_rows: int) -> pd.DataFrame:
    """Read only enough leading rows to locate the VRN header (keeps memory low)."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path, header=None, dtype=str, nrows=scan_rows)
    return pd.read_excel(path, header=None, dtype=str, nrows=scan_rows)


def _read_vrn_column(path: Path, vrn_col_idx: int) -> pd.Series:
    """Read only the VRN column for the full file."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        frame = pd.read_csv(
            path,
            header=None,
            dtype=str,
            usecols=[vrn_col_idx],
        )
    else:
        frame = pd.read_excel(
            path,
            header=None,
            dtype=str,
            usecols=[vrn_col_idx],
        )
    if frame.empty:
        return pd.Series(dtype=str)
    return frame.iloc[:, 0]


def extract_vrns_from_file(path: Path, aliases) -> list[str]:
    scan_rows = int(CONFIG.get("HEADER_SCAN_ROWS", 10))
    preview = _read_header_preview(path, scan_rows)
    if preview.empty:
        print(f"  Skip (empty): {path.name}")
        return []

    found = _find_vrn_header(preview, aliases, scan_rows)
    data_start_row: int
    vrn_col_idx: int
    source_label: str

    if found:
        header_row, vrn_col_idx, header_label = found
        data_start_row = header_row + 1
        source_label = f"header '{header_label}' at row {header_row + 1}"
    else:
        # Title-only IDR Project Vehicles lists: no Veh Reg No. header.
        detect_rows = max(
            scan_rows,
            int(CONFIG.get("VALUE_DETECT_SCAN_ROWS", 40)),
        )
        detect_preview = (
            preview
            if len(preview) >= detect_rows
            else _read_header_preview(path, detect_rows)
        )
        detected = _detect_vrn_column_by_values(detect_preview)
        if not detected:
            print(
                f"  Skip (no VRN header or plate-like column in first "
                f"{detect_rows} rows): {path.name}"
            )
            return []
        data_start_row, vrn_col_idx = detected
        source_label = (
            f"plate-like values from row {data_start_row + 1} "
            f"(no VRN header)"
        )

    series = _read_vrn_column(path, vrn_col_idx)
    if series.empty:
        print(f"  Skip (empty VRN column): {path.name}")
        return []

    data = series.iloc[data_start_row:]
    values = [_clean_vrn(v) for v in data.tolist()]
    # Keep plate-like values only (drops leftover title / contractor text).
    values = [v for v in values if _looks_like_vrn(v)]
    print(
        f"  {path.name}: {source_label}, "
        f"col {vrn_col_idx + 1} -> {len(values)} VRN value(s)"
    )
    return values


def merge_concessionaire_files() -> Path:
    aliases = CONFIG["VRN_COLUMN_ALIASES"]
    out_col = CONFIG["OUTPUT_VRN_COLUMN"]
    output_path = Path(CONFIG["OUTPUT_FILE"]).expanduser().resolve()
    folder = Path(CONFIG["INPUT_FOLDER"]).expanduser().resolve()

    files = _list_input_files()
    if not files:
        raise FileNotFoundError(
            f"No .xlsx / .xls / .csv files found in INPUT_FOLDER:\n  {folder}"
        )

    print(f"Input folder: {folder}")
    print(f"Found {len(files)} file(s) to merge:")
    all_vrns: list[str] = []
    notes: list[str] = []
    for path in files:
        try:
            extracted = extract_vrns_from_file(path, aliases)
            all_vrns.extend(extracted)
            if not extracted:
                notes.append(f"{path.name}: no VRN values")
        except Exception as exc:
            note = f"{path.name}: {exc}"
            notes.append(note)
            print(f"  Error reading {note}")

    if not all_vrns:
        detail = "; ".join(notes) if notes else "no usable rows"
        raise ValueError(
            "No VRN values extracted from any input file. "
            f"Checked {len(files)} file(s). {detail}. "
            "Concessionaire slot needs a vehicle list with plates "
            "(VRN / VEH REG NO header, or a Project Vehicles sheet with "
            "registration numbers in a data column)."
        )

    # Preserve first-seen order while de-duplicating
    unique_vrns = list(dict.fromkeys(all_vrns))
    merged = pd.DataFrame({out_col: unique_vrns})

    output_path.parent.mkdir(parents=True, exist_ok=True)
    merged.to_excel(output_path, index=False)

    print(
        f"\nMerged {len(unique_vrns)} unique VRN(s) "
        f"(from {len(all_vrns)} raw) into:\n  {output_path}"
    )
    print(f"Output column: '{out_col}'")
    return output_path


def main():
    _apply_env_overrides()
    print("=== Concessionaire / Project Vehicles VRN Merge ===\n")
    merge_concessionaire_files()
    print("\n=== Done ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", flush=True)
        sys.exit(1)
