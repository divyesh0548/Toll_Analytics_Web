from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

import pandas as pd

SUPPORTED = {".csv", ".xlsx", ".xls", ".xlsm"}


def _key(value: object) -> str:
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return re.sub(r"\s+", " ", str(value or "").replace("\ufeff", "").strip()).casefold()


def _text(value: object) -> str:
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _read_raw(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        try:
            return pd.read_csv(
                path, header=None, dtype=str, encoding="utf-8-sig", engine="python",
                on_bad_lines="warn", keep_default_na=False,
            )
        except UnicodeDecodeError:
            return pd.read_csv(
                path, header=None, dtype=str, encoding="cp1252", engine="python",
                on_bad_lines="warn", keep_default_na=False,
            )
    try:
        return pd.read_excel(
            path, sheet_name=0, header=None, dtype=object, engine="calamine"
        )
    except Exception as exc:
        raise ValueError(f"Could not read Excel input {path.name}: {exc}") from exc


def _header_index(raw: pd.DataFrame) -> int:
    best_index = None
    best_score = (-1, -1, -1.0)
    for index in range(min(len(raw), 60)):
        cells = [value for value in raw.iloc[index].tolist() if _text(value)]
        if len(cells) < 2:
            continue
        keys = [_key(value) for value in cells]
        unique_ratio = len(set(keys)) / len(keys)
        text_ratio = sum(not isinstance(value, (int, float)) for value in cells) / len(cells)
        score = (len(cells), len(set(keys)), text_ratio + unique_ratio)
        if score > best_score:
            best_score = score
            best_index = index
    if best_index is None:
        raise ValueError("Could not detect a header row in the first 60 rows.")
    return best_index


def _headers(raw: pd.DataFrame, index: int) -> list[str]:
    result = []
    seen: dict[str, int] = {}
    for value in raw.iloc[index].tolist():
        label = re.sub(r"\s+", " ", _text(value).replace("\ufeff", "").strip())
        if not label:
            label = ""
        key = _key(label)
        if key:
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                label = f"{label} ({seen[key]})"
        result.append(label)
    return result


def merge(input_type: str, input_dir: Path, output_file: Path) -> None:
    files = sorted(
        path for path in input_dir.iterdir()
        if path.is_file() and path.suffix.lower() in SUPPORTED and not path.name.startswith("~$")
    )
    if not files:
        raise FileNotFoundError(f"No supported {input_type.upper()} files found in {input_dir}")

    loaded = []
    for path in files:
        raw = _read_raw(path)
        if raw.empty:
            raise ValueError(f"Input file is empty: {path.name}")
        header_index = _header_index(raw)
        names = _headers(raw, header_index)
        index_by_key = {}
        for position, name in enumerate(names):
            key = _key(name)
            if key and key not in index_by_key:
                index_by_key[key] = position
        loaded.append((path, raw, header_index, names, index_by_key))
        print(f"Read {path.name}: header row {header_index + 1}, {len(index_by_key)} named columns", flush=True)

    common_keys = set(loaded[0][4])
    for _, _, _, _, mapping in loaded[1:]:
        common_keys.intersection_update(mapping)
    first_names, first_map = loaded[0][3], loaded[0][4]
    ordered_keys = [
        _key(name) for name in first_names
        if _key(name) and _key(name) in common_keys
    ]
    # A duplicated source label is included once, as its first occurrence.
    ordered_keys = list(dict.fromkeys(ordered_keys))
    if not ordered_keys:
        raise ValueError("The selected files have no common named columns.")
    output_headers = [first_names[first_map[key]] for key in ordered_keys]
    print(f"Common columns ({len(output_headers)}): {output_headers}", flush=True)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    rows_written = 0
    with output_file.open("w", encoding="utf-8-sig", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(output_headers)
        for path, raw, header_index, _, mapping in loaded:
            positions = [mapping[key] for key in ordered_keys]
            count_before = rows_written
            for row in raw.iloc[header_index + 1 :].itertuples(index=False, name=None):
                values = [row[position] if position < len(row) else "" for position in positions]
                if all(not _text(value) for value in values):
                    continue
                writer.writerow([_text(value) for value in values])
                rows_written += 1
            print(f"Merged {rows_written - count_before} row(s) from {path.name}", flush=True)
    print(f"Wrote {rows_written} row(s) to {output_file}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge files while retaining common columns.")
    parser.add_argument("--input-type", choices=("vrn", "etc", "pass"), required=True)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        merge(args.input_type, args.input_dir, args.output_file)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
