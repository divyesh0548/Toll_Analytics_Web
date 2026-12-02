"""Create E10-A/B/C CSVs from an existing merged E10 output."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

SEGMENT_FILENAMES = (
    "e10a_overweight.csv",
    "e10b_overweight.csv",
    "e10c_overweight.csv",
)


def produce_segment_files(
    merged_path: str | Path,
    *,
    overwrite: bool = False,
) -> dict[str, Path]:
    """Write non-empty E10-A/B/C segments beside the merged CSV."""
    source = Path(merged_path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Merged E10 CSV not found: {source}")

    destinations = [source.parent / name for name in SEGMENT_FILENAMES]
    existing = [path for path in destinations if path.exists()]
    if existing and not overwrite:
        names = ", ".join(path.name for path in existing)
        raise FileExistsError(
            f"Refusing to overwrite existing segment file(s): {names}. "
            "Pass --overwrite to replace them."
        )

    e10_dir = str(Path(__file__).resolve().parent)
    if e10_dir not in sys.path:
        sys.path.insert(0, e10_dir)

    from Main_E10 import write_segment_output_files

    outputs = write_segment_output_files(source)
    if overwrite:
        generated = set(outputs.values())
        for path in destinations:
            if path not in generated and path.is_file():
                path.unlink()
    return outputs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Split an existing E10 merged CSV into E10-A/B/C files."
    )
    parser.add_argument("merged_csv", type=Path, help="Path to e10_vrn_etc_merged.csv")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing e10a/e10b/e10c_overweight.csv files.",
    )
    args = parser.parse_args()

    outputs = produce_segment_files(args.merged_csv, overwrite=args.overwrite)
    if not outputs:
        print("No segment files were produced; no rows matched E10-A/B/C.")
        return 1
    for code, path in outputs.items():
        print(f"{code}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
