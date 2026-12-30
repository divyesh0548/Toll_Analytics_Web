"""Read vehicle numbers from Concessionaire exclusion files."""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from common.header_match import normalize_header_match


def normalize_vehicle(value) -> str:
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip().upper()
    if text in {"", "NAN", "NONE", "NAT"}:
        return ""
    return re.sub(r"[^A-Z0-9]", "", text)


def _read_frame(path: Path, *, sheet_name=0, header=0, nrows=None) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(
            path,
            header=header,
            nrows=nrows,
            dtype=str,
            encoding="utf-8-sig",
            low_memory=False,
        )
    return pd.read_excel(
        path, sheet_name=sheet_name, header=header, nrows=nrows, dtype=str
    )


def load_concessionaire_vehicles(folder: str | Path, aliases: list[str]) -> set[str]:
    """Load unique vehicle identifiers, detecting the header in each file/sheet."""
    root = Path(folder)
    if not root.is_dir():
        return set()
    wanted = {normalize_header_match(alias) for alias in aliases if str(alias).strip()}
    if not wanted:
        raise RuntimeError("Vehicle-number aliases are not configured for Concessionaire files.")

    files = sorted(
        path for path in root.iterdir()
        if path.is_file() and path.suffix.lower() in {".xlsx", ".xls", ".xlsm", ".csv"}
        and not path.name.startswith("~$")
    )
    vehicles: set[str] = set()
    for path in files:
        if path.suffix.lower() == ".csv":
            sheets = [(0, _read_frame(path, nrows=40))]
        else:
            samples = pd.read_excel(path, sheet_name=None, header=None, nrows=40, dtype=str)
            sheets = list(samples.items())
        selected = None
        for sheet_name, sample in sheets:
            for header_index in range(len(sample)):
                header_values = [normalize_header_match(value) for value in sample.iloc[header_index]]
                vehicle_index = next(
                    (index for index, value in enumerate(header_values) if value in wanted),
                    None,
                )
                if vehicle_index is not None:
                    selected = (sheet_name, header_index, vehicle_index)
                    break
            if selected:
                break
        if selected is None:
            raise RuntimeError(
                f"Could not find a vehicle-number column in Concessionaire file "
                f"{path.name}. Tried aliases: {aliases!r}."
            )
        sheet_name, header_index, vehicle_index = selected
        frame = _read_frame(path, sheet_name=sheet_name, header=header_index)
        if vehicle_index >= len(frame.columns):
            raise RuntimeError(f"Could not read vehicle-number column in {path.name}.")
        vehicles.update(
            value for value in frame.iloc[:, vehicle_index].map(normalize_vehicle).tolist()
            if value
        )
    return vehicles
