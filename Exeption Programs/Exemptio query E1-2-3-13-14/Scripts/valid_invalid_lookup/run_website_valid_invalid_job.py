"""
CLI entry used by the Website exception-job worker for Valid/Invalid Lookup (E05 prep).

Uploads invalid_table.csv to S3 as a non-final staging file (exception_type_id=5).
Does NOT update audit_exception_metrics.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from datetime import datetime
from pathlib import Path


def _nonempty(series):
    return series.notna() & series.astype(str).str.strip().ne("")


def _canonicalize_lifecycle_headers(frame, alias_groups, user_mapping, normalize):
    """Coalesce aliases so files with different header spellings can be stacked."""
    frame = frame.copy()
    frame.columns = [str(column).strip() for column in frame.columns]

    groups = {}
    for canonical, aliases in alias_groups.items():
        candidates = [canonical, *(aliases or [])]
        selected = user_mapping.get(canonical)
        if selected:
            candidates.append(selected)
        keys = {normalize(candidate) for candidate in candidates if normalize(candidate)}
        sources = [column for column in frame.columns if normalize(column) in keys]
        if not sources:
            continue
        groups[canonical] = sources

    drop = set()
    for canonical, sources in groups.items():
        if canonical in sources:
            primary = canonical
        else:
            primary = sources[0]
        merged = frame[primary].copy()
        for source in sources:
            if source == primary:
                continue
            empty = ~_nonempty(merged)
            if bool(empty.any()):
                merged.loc[empty] = frame.loc[empty, source]
            drop.add(source)
        frame[canonical] = merged
        if primary != canonical:
            drop.add(primary)

    if drop:
        frame = frame.drop(columns=[column for column in drop if column in frame.columns])
    return frame


def _merge_lifecycle_inputs(lifecycle_paths, output_dir, vil):
    if len(lifecycle_paths) == 1:
        return lifecycle_paths[0]

    unique_paths = []
    seen_hashes = set()
    for path in lifecycle_paths:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        fingerprint = digest.hexdigest()
        if fingerprint in seen_hashes:
            print(
                f"Valid/Invalid Lookup: skipping duplicate lifecycle upload "
                f"'{path.name}' (same file content)."
            )
            continue
        seen_hashes.add(fingerprint)
        unique_paths.append(path)

    lifecycle_paths = unique_paths
    if len(lifecycle_paths) == 1:
        return lifecycle_paths[0]

    alias_groups = dict(vil._effective_valid_invalid_header_mapping())
    alias_groups["Reader Read Time"] = list(
        dict.fromkeys(
            [
                "Reader Read Time",
                "Date & Time",
                "Date Time",
                "Transaction Date Time",
                "Transaction Date",
                "Txn Date",
                "Txn Date Time",
                "DATETIME",
                "Date",
            ]
        )
    )
    user_mapping = getattr(vil, "USER_HEADER_MAPPING", {}) or {}
    normalized_frames = []
    union_columns = []

    for path in lifecycle_paths:
        header_frame = vil.load_lifecycle_dataframe(path, nrows=0)
        header_frame = _canonicalize_lifecycle_headers(
            header_frame,
            alias_groups,
            user_mapping,
            vil.normalize_header_match,
        )
        normalized_frames.append((path, header_frame.columns.tolist()))
        for column in header_frame.columns:
            if column not in union_columns:
                union_columns.append(column)

    merged_path = output_dir / "merged_lifecycle_inputs.csv"
    merged_path.unlink(missing_ok=True)
    total_rows = 0
    for index, (path, _columns) in enumerate(normalized_frames):
        frame = vil.load_lifecycle_dataframe(path)
        frame = _canonicalize_lifecycle_headers(
            frame,
            alias_groups,
            user_mapping,
            vil.normalize_header_match,
        )
        row_count = len(frame)
        total_rows += row_count
        for column in union_columns:
            if column not in frame.columns:
                frame[column] = ""
        frame.to_csv(
            merged_path,
            index=False,
            columns=union_columns,
            mode="w" if index == 0 else "a",
            header=index == 0,
            encoding="utf-8-sig" if index == 0 else "utf-8",
        )
        print(
            f"Valid/Invalid Lookup: merged '{path.name}' "
            f"({row_count:,} rows)."
        )
        del frame

    print(
        f"Valid/Invalid Lookup: combined {len(lifecycle_paths)} lifecycle files "
        f"into '{merged_path.name}' ({total_rows:,} rows)."
    )
    return merged_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Valid/Invalid Lookup for a Website job")
    parser.add_argument(
        "--lifecycle-file",
        action="append",
        required=True,
        help="Lifecycle/ETC input file; may be supplied more than once.",
    )
    parser.add_argument("--plaza-identifier", required=True)
    parser.add_argument("--entity-name", default="", help="Legacy plaza_rates key")
    parser.add_argument("--rates-file", default="", help="Uploaded plaza rates workbook")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--upload-staging", default="1")
    args = parser.parse_args()

    lifecycle_paths = [Path(value).expanduser().resolve() for value in args.lifecycle_file]
    missing_lifecycle = [path for path in lifecycle_paths if not path.is_file()]
    if missing_lifecycle:
        print(
            "ERROR: lifecycle file(s) not found: "
            + ", ".join(str(path) for path in missing_lifecycle)
        )
        return 1

    plaza_identifier = str(args.plaza_identifier).strip()
    entity_name = str(args.entity_name).strip()
    rates_file = Path(args.rates_file).expanduser().resolve() if args.rates_file else None
    if not plaza_identifier or (not entity_name and rates_file is None):
        print("ERROR: plaza_identifier and either entity_name or rates-file are required")
        return 1
    if rates_file is not None and not rates_file.is_file():
        print(f"ERROR: rates workbook not found: {rates_file}")
        return 1

    output_dir = Path(args.output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    os.environ["VALID_INVALID_LIFECYCLE_PATH"] = str(lifecycle_paths[0])
    os.environ["VALID_INVALID_OUTPUT_DIR"] = str(output_dir)
    if entity_name:
        os.environ["VALID_INVALID_PLAZA_NAME"] = entity_name
    else:
        os.environ.pop("VALID_INVALID_PLAZA_NAME", None)
    if rates_file is not None:
        os.environ["VALID_INVALID_RATES_PATH"] = str(rates_file)
    else:
        os.environ.pop("VALID_INVALID_RATES_PATH", None)

    here = Path(__file__).resolve().parent
    scripts_dir = here.parent
    portal_root = scripts_dir.parent
    exception_root = portal_root.parent
    e4_dir = exception_root / "E4"
    for path in (e4_dir, portal_root, scripts_dir, here):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))

    print(
        f"Starting Valid/Invalid Lookup lifecycle_files={len(lifecycle_paths)} "
        f"rates_file={str(rates_file) if rates_file else 'server table'} "
        f"plaza_identifier={plaza_identifier}"
    )
    print(
        "Valid/Invalid Lookup lifecycle input files: "
        + ", ".join(path.name for path in lifecycle_paths)
    )

    import Valid_Invalid_Full_Process as vil  # noqa: WPS433
    lifecycle = _merge_lifecycle_inputs(lifecycle_paths, output_dir, vil)
    vil.LIFECYCLE_INPUT_PATH = str(lifecycle)
    os.environ["VALID_INVALID_LIFECYCLE_PATH"] = str(lifecycle)
    print(f"Valid/Invalid Lookup input: {lifecycle}")

    try:
        vil.main()
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}")
        return 1

    invalid_path = output_dir / "invalid_table.csv"
    if not invalid_path.is_file():
        print(f"ERROR: invalid_table.csv was not produced at {invalid_path}")
        return 1

    upload = str(args.upload_staging).strip().lower() in {"1", "true", "yes", "on"}
    if not upload:
        print("UPLOAD staging skipped.")
        return 0

    if str(exception_root) not in sys.path:
        sys.path.insert(0, str(exception_root))
    from common.s3_output_upload import (  # noqa: E402
        month_label_from_periods,
        upload_exception_output,
    )

    # Month label from file mtime day is weak; use "staging" + stamp in file name.
    # Prefer detecting dates from the invalid table when possible.
    month_label = "staging"
    try:
        import pandas as pd

        sample = pd.read_csv(invalid_path, nrows=5000, low_memory=False)
        date_col = None
        for candidate in (
            "Reader Read Time",
            "Date & Time",
            "Settlement Date",
            "Tag Read Date Time",
        ):
            if candidate in sample.columns:
                date_col = candidate
                break
        if date_col:
            parsed = pd.to_datetime(sample[date_col], errors="coerce")
            periods = {
                (int(ts.year), int(ts.month))
                for ts in parsed.dropna()
            }
            if periods:
                month_label = month_label_from_periods(sorted(periods))
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: could not derive month_label from invalid table ({exc})")

    if str(os.getenv("SEPARATE_EXCEPTION_JOB", "0")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        print("Separate Exception Job: skipping month-based staging S3 upload.")
        return 0

    plaza_safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in entity_name)
    print(
        f"Uploading staging invalid_table for plaza={entity_name!r} "
        f"month_label={month_label!r} (is_final_output=False)…"
    )
    upload_exception_output(
        invalid_path,
        plaza_identifier,
        exception_type_id=5,
        month_label=month_label,
        is_final_output=False,
        name_stem=f"invalid_table_{plaza_safe}_{datetime.now().strftime('%Y%m%d')}",
    )
    print("Staging invalid table uploaded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
