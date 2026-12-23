"""
CLI entry used by the Website exception-job worker for E05.

Usage:
  python run_website_e5_job.py \\
    --invalid-table <path> \\
    --rates-file <path> \\
    --plaza-identifier <uuid> \\
    [--ihmcl-file <path>] \\
    [--ihmcl-cache-dir <dir>] \\
    [--output-dir <dir>]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Run E5 for a Website job")
    parser.add_argument("--invalid-table", required=True)
    parser.add_argument(
        "--date-source-file",
        default="",
        help="Original lifecycle input used to identify months with no E05 output.",
    )
    parser.add_argument("--rates-file", required=True)
    parser.add_argument("--plaza-identifier", required=True)
    parser.add_argument("--ihmcl-file", default="")
    parser.add_argument("--ihmcl-cache-dir", default="")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--update-metrics", default="1")
    parser.add_argument("--upload-output", default="1")
    parser.add_argument("--dry-run", default="0")
    parser.add_argument(
        "--scrape-mode",
        default="",
        help=(
            "live = scrape missing IHMCL VRNs; "
            "export = write missing-vehicle CSV and stop (exit 42)"
        ),
    )
    args = parser.parse_args()

    invalid_table = Path(args.invalid_table).expanduser().resolve()
    if not invalid_table.is_file():
        print(f"ERROR: invalid table not found: {invalid_table}")
        return 1
    rates_file = Path(args.rates_file).expanduser().resolve()
    if not rates_file.is_file():
        print(f"ERROR: rates workbook not found: {rates_file}")
        return 1

    plaza_identifier = str(args.plaza_identifier).strip()
    if not plaza_identifier:
        print("ERROR: plaza_identifier is required")
        return 1

    e5_dir = Path(__file__).resolve().parent
    if str(e5_dir) not in sys.path:
        sys.path.insert(0, str(e5_dir))
    if str(e5_dir.parent) not in sys.path:
        sys.path.insert(0, str(e5_dir.parent))

    output_dir = str(args.output_dir or "").strip()
    if not output_dir:
        output_dir = str((invalid_table.parent.parent / "output").resolve())
    Path(output_dir).mkdir(parents=True, exist_ok=True)

    os.environ["E5_INPUT_FILE"] = str(invalid_table)
    date_source = str(args.date_source_file or "").strip()
    if date_source:
        date_source_path = Path(date_source).expanduser().resolve()
        if not date_source_path.exists():
            print(f"ERROR: E05 date source not found: {date_source_path}")
            return 1
        os.environ["E5_DATE_SOURCE_FILE"] = str(date_source_path)
    else:
        os.environ.pop("E5_DATE_SOURCE_FILE", None)
    os.environ["E5_PLAZA_IDENTIFIER"] = plaza_identifier
    os.environ["E5_RATES_FILE"] = str(rates_file)
    os.environ["E5_OUTPUT_DIR"] = output_dir
    os.environ["E5_METRICS_DB_UPDATE"] = (
        "1"
        if str(args.update_metrics).strip().lower() in {"1", "true", "yes", "on"}
        else "0"
    )
    os.environ["E5_UPLOAD_OUTPUT_TO_S3"] = (
        "1"
        if str(args.upload_output).strip().lower() in {"1", "true", "yes", "on"}
        else "0"
    )
    os.environ["E5_DB_DRY_RUN"] = (
        "1"
        if str(args.dry_run).strip().lower() in {"1", "true", "yes", "on"}
        else "0"
    )

    ihmcl = str(args.ihmcl_file or "").strip()
    if ihmcl:
        ihmcl_path = Path(ihmcl).expanduser().resolve()
        if not ihmcl_path.is_file():
            print(f"ERROR: IHMCL file not found: {ihmcl_path}")
            return 1
        os.environ["E5_IHMCL_INPUT_FILE"] = str(ihmcl_path)
    else:
        os.environ.pop("E5_IHMCL_INPUT_FILE", None)

    cache_dir = str(args.ihmcl_cache_dir or "").strip()
    if cache_dir:
        cache_path = Path(cache_dir).expanduser().resolve()
        cache_path.mkdir(parents=True, exist_ok=True)
        os.environ["E5_IHMCL_CACHE_DIR"] = str(cache_path)
        os.environ["E5_IHMCL_CHECKPOINT_DIR"] = str(cache_path / "sessions")
    else:
        os.environ.pop("E5_IHMCL_CACHE_DIR", None)
        os.environ.pop("E5_IHMCL_CHECKPOINT_DIR", None)

    scrape_mode = str(args.scrape_mode or "").strip().lower()
    if scrape_mode in {"live", "export"}:
        os.environ["E5_SCRAPE_MODE"] = scrape_mode
    else:
        os.environ.pop("E5_SCRAPE_MODE", None)

    print(
        f"Starting E5 invalid_table={invalid_table} rates_file={rates_file} "
        f"plaza_identifier={plaza_identifier} "
        f"ihmcl={'yes' if ihmcl else 'scrape'} "
        f"scrape_mode={os.environ.get('E5_SCRAPE_MODE') or 'default'}"
    )
    import Main_E5 as e5  # noqa: WPS433

    sys.argv = [sys.argv[0]]
    return int(e5.main())


if __name__ == "__main__":
    raise SystemExit(main())
