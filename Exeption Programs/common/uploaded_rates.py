"""Load uploaded plaza rate workbooks into the legacy class-indexed shape."""

from __future__ import annotations

import re
import sys
from functools import lru_cache
from pathlib import Path

import pandas as pd


def require_uploaded_rates_file(path: str | Path | None, program: str) -> str:
    rate_path = Path(path).expanduser().resolve() if str(path or "").strip() else None
    if rate_path is None:
        raise RuntimeError(
            f"{program} cannot start because the rates file is missing. "
            "Upload one rates workbook for this job and retry."
        )
    if not rate_path.is_file():
        raise RuntimeError(
            f"{program} cannot start because the uploaded rates file was not found: "
            f"{rate_path}"
        )
    return str(rate_path)


@lru_cache(maxsize=16)
def _load_cached_rate_book(path_text: str, modified_ns: int) -> dict[str, dict[int, float]]:
    """Read the standard rates workbook used by E05 (TC class + journey columns)."""
    rate_path = Path(path_text)
    if not rate_path.is_file():
        raise FileNotFoundError(f"Rates workbook not found: {rate_path}")

    programs_root = Path(__file__).resolve().parents[1]
    valid_invalid_dir = (
        programs_root
        / "Exemptio query E1-2-3-13-14"
        / "Scripts"
        / "valid_invalid_lookup"
    )
    if str(valid_invalid_dir) not in sys.path:
        sys.path.insert(0, str(valid_invalid_dir))
    from Valid_Invalid_Full_Process import load_rates_from_file
    from valid_invalid_config import (
        UPDATED_JOURNEY_TYPE_CONT,
        UPDATED_JOURNEY_TYPE_LOCAL,
        UPDATED_JOURNEY_TYPE_SINGLE,
    )

    melted = load_rates_from_file(rate_path)
    class_to_index = {
        "car": 1,
        "carjeepvan": 1,
        "carjeep": 1,
        "lmv": 1,
        "lcv": 2,
        "lcvminibus": 2,
        "trk2axle": 3,
        "truck2axle": 3,
        "bustruck2axle": 3,
        "bus2axle": 3,
        "bus": 3,
        "truck3axle": 4,
        "bustruck3axle": 4,
        "mav": 5,
        "mav4to6axle": 5,
        "4to6axle": 5,
        "truck4axle": 5,
        "truck5axle": 5,
        "truck6axle": 5,
        "osv": 6,
        "oversized": 6,
        "truck7axle": 6,
        "oversizedvehicle": 6,
    }
    journey_names = {
        UPDATED_JOURNEY_TYPE_SINGLE: "single",
        UPDATED_JOURNEY_TYPE_CONT: "return",
        UPDATED_JOURNEY_TYPE_LOCAL: "local",
    }
    book: dict[str, dict[int, float]] = {key: {} for key in journey_names.values()}
    for _, row in melted.iterrows():
        class_key = re.sub(r"[^a-z0-9]", "", str(row["TC Class"]).casefold())
        class_index = class_to_index.get(class_key)
        journey_key = journey_names.get(str(row["Attribute"]))
        if class_index is None or journey_key is None or pd.isna(row["value"]):
            continue
        book[journey_key].setdefault(class_index, float(row["value"]))

    missing = [key for key, values in book.items() if not values]
    if missing:
        raise ValueError(
            "Rates workbook has no usable class-indexed rate(s) for: "
            + ", ".join(missing)
        )
    return book


def load_uploaded_rate_book(path: str | Path) -> dict[str, dict[int, float]]:
    rate_path = Path(path).expanduser().resolve()
    if not rate_path.is_file():
        raise FileNotFoundError(f"Rates workbook not found: {rate_path}")
    return _load_cached_rate_book(str(rate_path), rate_path.stat().st_mtime_ns)
