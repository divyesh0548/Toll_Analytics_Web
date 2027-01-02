"""Run E04, E05, and E06 locally across a mid-month rate change.

Each original query is run twice, once with each uploaded rates workbook. Rows
from each run are then selected by their relevant transaction/pass date and
written into one combined workbook. The two rate-specific runs suppress their
own output publishing; after combining, this runner updates audit metrics once
and uploads the combined final workbook once, using the existing query helpers.
E05 and E06 stage the Website's shared S3 cache before processing and publish
new scrape cache checkpoints.

Edit the paths in CONFIGURATION below, then run with the toll Python env:
    python run_rate_period_queries.py
"""

from __future__ import annotations

import os
import importlib
import subprocess
import sys
import tempfile
import traceback
import uuid
from datetime import date
from pathlib import Path

import pandas as pd


PROGRAMS_ROOT = Path(__file__).resolve().parents[1]
E4_ROOT = PROGRAMS_ROOT / "E4"
E5_ROOT = PROGRAMS_ROOT / "E5"
E6_ROOT = PROGRAMS_ROOT / "E6"
OUTPUT_ROOT = Path(__file__).resolve().parent / "output"

# ---------------------------- CONFIGURATION ----------------------------
PLAZA_IDENTIFIER = "1cc224a2-3112-4ea1-a5f5-b857a15d4d88"
RATE_CUTOFF = date(2026, 8, 11)  # Before: < Aug 11; After: >= Aug 11
RATES_BEFORE_CUTOFF: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\Dasarkhed_before_11th_Aug_Rates.xlsx"
)
RATES_FROM_CUTOFF: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\Dasarkhed_after_11th_Aug_Rates.xlsx"
)

# E04: use folders containing the local input files for this plaza.
E04_PASS_FOLDER: Path | None = Path(r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\Pass")
E04_ETC_FOLDER: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\ETC"
)
E04_VRN_FOLDER: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\VRN"
)
E04_CONCESSIONAIRE_FOLDER: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\Concessionaire"
)  # Optional.

# E05: invalid_table is the input to E05, not the earlier Valid/Invalid input.
E05_INVALID_TABLE: Path | None = Path(r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\Invalid\invalid_table.csv")
E05_DATE_SOURCE_FILE: Path | None = None  # Optional lifecycle source for empty months.
E05_IHMCL_FILE: Path | None = None  # Optional local IHMCL seed; shared S3 cache is also used.

# E06: local permit files seed the lookup; shared S3 cache and live scraping fill misses.
E06_ETC_FOLDER: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\ETC"
)
E06_VRN_FOLDER: Path | None = Path(
    r"C:\Divyesh\Toll Analytics Dashboard\Exeption Programs\Manual_Rate_Period_E04_E05_E06\VRN"
)
E06_PERMIT_FOLDER: Path | None = None

# Select exactly one query per run: "E04", "E05", or "E06".
QUERY_TO_RUN = "E06"
# ----------------------------------------------------------------------


def _configured_path(
    path: Path | None, label: str, *, required: bool = True
) -> Path | None:
    value = Path(path).expanduser() if path is not None else None
    if value is None:
        if required:
            raise ValueError(f"Set {label} in the CONFIGURATION section first.")
        return None
    value = value.resolve()
    if not value.exists():
        raise FileNotFoundError(f"{label} does not exist: {value}")
    return value


def _run(command: list[str], *, cwd: Path, env: dict[str, str], label: str) -> None:
    print(f"\n[{label}] Running original query with local rates…", flush=True)
    print(" ".join(f'"{part}"' if " " in part else part for part in command), flush=True)
    completed = subprocess.run(command, cwd=cwd, env=env, check=False)
    if completed.returncode != 0:
        raise RuntimeError(
            f"{label} failed with exit code {completed.returncode}. "
            "See the query output above."
        )


def _run_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if extra:
        env.update(extra)
    return env


def _run_e04(period: str, rates: Path, run_dir: Path) -> Path:
    pass_folder = _configured_path(E04_PASS_FOLDER, "E04_PASS_FOLDER")
    etc_folder = _configured_path(E04_ETC_FOLDER, "E04_ETC_FOLDER")
    vrn_folder = _configured_path(E04_VRN_FOLDER, "E04_VRN_FOLDER")
    concessionaire = _configured_path(
        E04_CONCESSIONAIRE_FOLDER, "E04_CONCESSIONAIRE_FOLDER", required=False
    )
    assert pass_folder and etc_folder and vrn_folder
    run_dir.mkdir(parents=True, exist_ok=True)
    output = run_dir / "e04_rate_run.xlsx"
    env = _run_env(
        extra={
            "E4_ETC_INPUT_FOLDER": str(etc_folder),
            "E4_VRN_INPUT_FOLDER": str(vrn_folder),
            **(
                {"E4_CONCESSIONAIRE_INPUT_FOLDER": str(concessionaire)}
                if concessionaire
                else {}
            ),
        }
    )
    if not concessionaire:
        env.pop("E4_CONCESSIONAIRE_INPUT_FOLDER", None)
    command = [
        sys.executable,
        str(E4_ROOT / "run_website_e4_job.py"),
        "--pass-folder", str(pass_folder),
        "--plaza-identifier", PLAZA_IDENTIFIER.strip(),
        "--rates-file", str(rates),
        "--output-file", str(output),
        "--update-metrics", "0",
        "--upload-output", "0",
        "--dry-run", "1",
    ]
    _run(command, cwd=E4_ROOT, env=env, label=f"E04 {period}")
    if not output.is_file():
        # E04 intentionally removes the workbook when filters leave no rows.
        # Keep an empty schema so the combined run can still record no-output
        # months from the original pass inputs, just like the website flow.
        pd.DataFrame(
            columns=["Start Effective Date", "Loss", "Trips taken"]
        ).to_excel(output, index=False)
    return output


def _run_e05(period: str, rates: Path, run_dir: Path) -> Path:
    invalid_table = _configured_path(E05_INVALID_TABLE, "E05_INVALID_TABLE")
    ihmcl_file = _configured_path(
        E05_IHMCL_FILE, "E05_IHMCL_FILE", required=False
    )
    date_source = _configured_path(
        E05_DATE_SOURCE_FILE, "E05_DATE_SOURCE_FILE", required=False
    )
    assert invalid_table
    run_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(E5_ROOT / "run_website_e5_job.py"),
        "--invalid-table", str(invalid_table),
        "--rates-file", str(rates),
        "--plaza-identifier", PLAZA_IDENTIFIER.strip(),
        "--output-dir", str(run_dir),
        "--update-metrics", "0",
        "--upload-output", "0",
        "--dry-run", "1",
    ]
    if ihmcl_file:
        command.extend(("--ihmcl-file", str(ihmcl_file)))
    if date_source:
        command.extend(("--date-source-file", str(date_source)))
    local_cache = run_dir / "local_ihmcl_cache"
    local_cache.mkdir(parents=True, exist_ok=True)
    _run(
        command,
        cwd=E5_ROOT,
        env=_run_env(
            extra={
                "E5_LOCAL_ONLY": "0",
                "E5_IHMCL_CACHE_DIR": str(local_cache),
                "E5_IHMCL_S3_CHECKPOINT_INTERVAL_SECONDS": "300",
            }
        ),
        label=f"E05 {period}",
    )
    outputs = sorted(run_dir.glob("*.xlsx"))
    if not outputs:
        output = run_dir / "e05_empty.xlsx"
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            pd.DataFrame(
                columns=["Reader Read Time", "Exception Value"]
            ).to_excel(writer, sheet_name="Upto Lcv", index=False)
            pd.DataFrame(
                columns=["Reader Read Time", "Exception Value", "Matched"]
            ).to_excel(writer, sheet_name="2-axel and above", index=False)
        outputs = [output]
    if len(outputs) != 1:
        raise RuntimeError(
            f"Expected one E05 workbook in {run_dir}; found "
            f"{[path.name for path in outputs]}"
        )
    return outputs[0]


def _run_e06(period: str, rates: Path, run_dir: Path) -> Path:
    print(f"\nE06 {period}: validating input folders and rates…", flush=True)
    etc_folder = _configured_path(E06_ETC_FOLDER, "E06_ETC_FOLDER")
    vrn_folder = _configured_path(E06_VRN_FOLDER, "E06_VRN_FOLDER")
    permit_folder = _configured_path(
        E06_PERMIT_FOLDER, "E06_PERMIT_FOLDER", required=False
    )
    assert etc_folder and vrn_folder
    run_dir.mkdir(parents=True, exist_ok=True)
    output = run_dir / "e06_rate_run.xlsx"
    permit_cache_dir = run_dir / "permit_cache"
    permit_cache_dir.mkdir(parents=True, exist_ok=True)

    print(
        f"E06 {period}: connecting to the shared permit cache and staging recent files…",
        flush=True,
    )
    e5 = _import_from_program("Main_E5", E5_ROOT)
    app, worker, _env_file = e5._standalone_ihmcl_checkpoint_runtime()
    with app.app_context():
        staged_count = worker._download_recent_permit_scrape_cache(permit_cache_dir)
    print(
        f"E06 {period}: staged {staged_count:,} recent shared permit cache file(s).",
        flush=True,
    )

    command = [
        sys.executable,
        str(E6_ROOT / "run_website_e6_job.py"),
        "--etc-folder", str(etc_folder),
        "--vrn-folder", str(vrn_folder),
        "--permit-cache-dir", str(permit_cache_dir),
        "--plaza-identifier", PLAZA_IDENTIFIER.strip(),
        "--rates-file", str(rates),
        "--output-file", str(output),
        "--update-metrics", "0",
        "--upload-output", "0",
        "--dry-run", "1",
    ]
    if permit_folder is not None:
        command.extend(["--permit-folder", str(permit_folder)])
    env = _run_env(
        extra={"E6_PERMIT_S3_CHECKPOINT_INTERVAL_SECONDS": "300"}
    )
    publisher = worker._PermitScrapeCacheCheckpointPublisher(
        permit_cache_dir,
        str(uuid.uuid4()),
        app,
    )
    publisher.start()
    try:
        print(
            f"E06 {period}: running query with {len(list(etc_folder.iterdir())):,} ETC "
            f"and {len(list(vrn_folder.iterdir())):,} VRN input file(s)…",
            flush=True,
        )
        _run(command, cwd=E6_ROOT, env=env, label=f"E06 {period}")
    finally:
        print(f"E06 {period}: flushing permit-cache checkpoint…", flush=True)
        publisher.stop_and_flush()
    print(f"E06 {period}: publishing newly scraped permit-cache files…", flush=True)
    with app.app_context():
        worker._publish_new_permit_scrape_cache(permit_cache_dir)
    print(f"E06 {period}: permit-cache checkpoint publishing finished.", flush=True)
    if not output.is_file():
        # An all-filtered E06 run can legitimately return no file. The final
        # metrics step uses source ETC months to record no-output periods.
        pd.DataFrame(columns=["read_datetime", "Loss"]).to_excel(
            output, index=False
        )
    return output


def _parse_dates(values: pd.Series) -> pd.Series:
    # Original queries normalize their output date fields; prefer day-first
    # because toll exports commonly use DD/MM/YYYY. ISO values parse the same.
    try:
        return pd.to_datetime(values, format="mixed", dayfirst=True, errors="coerce")
    except TypeError:
        return pd.to_datetime(values, dayfirst=True, errors="coerce")


def _choose_date_column(frame: pd.DataFrame, candidates: tuple[str, ...], label: str) -> str:
    normalized = {
        "".join(ch for ch in str(column).casefold() if ch.isalnum()): column
        for column in frame.columns
    }
    for candidate in candidates:
        key = "".join(ch for ch in candidate.casefold() if ch.isalnum())
        if key in normalized:
            return normalized[key]
    raise RuntimeError(
        f"Could not find the date column for {label}. Tried {candidates}; "
        f"available columns: {list(frame.columns)}"
    )


def _select_period_rows(
    frame: pd.DataFrame,
    candidates: tuple[str, ...],
    *,
    before: bool,
    label: str,
) -> pd.DataFrame:
    column = _choose_date_column(frame, candidates, label)
    dates = _parse_dates(frame[column])
    valid = dates.notna()
    mask = (dates.dt.date < RATE_CUTOFF) if before else (dates.dt.date >= RATE_CUTOFF)
    missing = int((~valid).sum())
    if missing:
        raise RuntimeError(
            f"{label}: {missing} row(s) have unreadable {column!r} dates; "
            "refusing to choose a rate period for them."
        )
    return frame.loc[mask].copy()


def _align_rate_run_columns(
    before_frame: pd.DataFrame, after_frame: pd.DataFrame, label: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if list(before_frame.columns) == list(after_frame.columns):
        return before_frame, after_frame
    if before_frame.empty and not after_frame.empty:
        return before_frame.reindex(columns=after_frame.columns), after_frame
    if after_frame.empty and not before_frame.empty:
        return before_frame, after_frame.reindex(columns=before_frame.columns)
    if before_frame.empty and after_frame.empty:
        columns = list(dict.fromkeys([*before_frame.columns, *after_frame.columns]))
        return before_frame.reindex(columns=columns), after_frame.reindex(columns=columns)
    raise RuntimeError(f"{label}: output columns differ between rate runs.")


def _combine_single_sheet(
    before_path: Path,
    after_path: Path,
    output: Path,
    candidates: tuple[str, ...],
    label: str,
) -> None:
    before_frame = pd.read_excel(before_path, sheet_name=0, dtype=object)
    after_frame = pd.read_excel(after_path, sheet_name=0, dtype=object)
    before_frame, after_frame = _align_rate_run_columns(
        before_frame, after_frame, label
    )
    early = _select_period_rows(before_frame, candidates, before=True, label=label)
    late = _select_period_rows(after_frame, candidates, before=False, label=label)
    combined = pd.concat((early, late), ignore_index=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    combined.to_excel(output, index=False)
    print(f"{label}: combined {len(early):,} pre-cutoff + {len(late):,} post-cutoff rows → {output}")


def _combine_e05(before_path: Path, after_path: Path, output: Path) -> None:
    date_candidates = ("Reader Read Time", "Exit Txn Reader TS", "Exit Txn TS", "Switch Txn TS", "Date & Time")
    before_book = pd.ExcelFile(before_path)
    after_book = pd.ExcelFile(after_path)
    if before_book.sheet_names != after_book.sheet_names:
        raise RuntimeError("E05: sheets differ between rate runs.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet in before_book.sheet_names:
            left = pd.read_excel(before_path, sheet_name=sheet, dtype=object)
            right = pd.read_excel(after_path, sheet_name=sheet, dtype=object)
            left, right = _align_rate_run_columns(
                left, right, f"E05 sheet {sheet!r}"
            )
            early = _select_period_rows(left, date_candidates, before=True, label=f"E05 {sheet}")
            late = _select_period_rows(right, date_candidates, before=False, label=f"E05 {sheet}")
            pd.concat((early, late), ignore_index=True).to_excel(
                writer, sheet_name=sheet[:31], index=False
            )
            print(f"E05 {sheet}: combined {len(early):,} pre-cutoff + {len(late):,} post-cutoff rows")


def _import_from_program(module_name: str, program_root: Path):
    root_text = str(program_root)
    if root_text not in sys.path:
        sys.path.insert(0, root_text)
    return importlib.import_module(module_name)


def _upload_final_output(path: Path, exception_type_id: int, periods: list[tuple[int, int]]) -> None:
    if not path.is_file() or not periods:
        print(f"No final output/month periods to upload for E{exception_type_id:02d}.")
        return
    common_root = PROGRAMS_ROOT
    if str(common_root) not in sys.path:
        sys.path.insert(0, str(common_root))
    from common.s3_output_upload import upload_exception_output

    print(f"Uploading final combined output {path.name} for {len(periods)} month(s)…")
    upload_exception_output(
        path,
        PLAZA_IDENTIFIER.strip(),
        exception_type_id=exception_type_id,
        month_periods=periods,
    )


def _e04_input_months() -> list[tuple[int, int]]:
    e4 = _import_from_program("E4_main", E4_ROOT)
    e4.PASS_INPUT_FOLDER = str(_configured_path(E04_PASS_FOLDER, "E04_PASS_FOLDER"))
    config = e4.load_config()
    periods: set[tuple[int, int]] = set()
    folder = Path(e4.PASS_INPUT_FOLDER)
    for path in e4.list_pass_files(folder, e4.EXCEL_EXTENSIONS):
        _headers, frame = e4.load_pass_file(
            path,
            keywords=config.get("header_keywords") or [],
            scan_rows=int(config.get("header_scan_rows") or 25),
            min_matches=int(config.get("min_header_matches") or 3),
        )
        periods.update(e4.months_from_pass_start(frame, config))
    return sorted(periods)


def _publish_e04(path: Path) -> None:
    metrics = _import_from_program("e4_db_update", E4_ROOT)
    frame = pd.read_excel(path, dtype=object)
    periods_rows = metrics.aggregate_monthly_loss_and_trips(
        frame,
        start_date_aliases=["Start Effective Date", "Pass Start Date", "Start Date"],
        loss_aliases=["Loss"],
        trips_aliases=["Trips taken", "Trips Taken", "Trip taken"],
        only_nonzero_trips=True,
    )
    if periods_rows:
        metrics.update_db_from_dataframe(
            frame,
            PLAZA_IDENTIFIER.strip(),
            exception_type_id=4,
            start_date_aliases=["Start Effective Date", "Pass Start Date", "Start Date"],
            loss_aliases=["Loss"],
            trips_aliases=["Trips taken", "Trips Taken", "Trip taken"],
            only_nonzero_trips=True,
        )
        _upload_final_output(
            path,
            4,
            [(int(row["year"]), int(row["month"])) for row in periods_rows],
        )
        return

    periods = _e04_input_months()
    if periods:
        metrics.update_db_zero_months(
            periods,
            PLAZA_IDENTIFIER.strip(),
            exception_type_id=4,
            status="no_trips",
            notes="No trips recorded for qualifying passes",
        )
    else:
        print("E04: no output and no input pass months were found for metrics.")


def _e05_input_months() -> list[tuple[int, int]]:
    e5 = _import_from_program("Main_E5", E5_ROOT)
    source = E05_DATE_SOURCE_FILE or E05_INVALID_TABLE
    source_path = _configured_path(source, "E05_DATE_SOURCE_FILE or E05_INVALID_TABLE")
    assert source_path
    paths = (
        sorted(
            p for p in source_path.iterdir()
            if p.is_file() and p.suffix.lower() in {".csv", ".xlsx", ".xls", ".xlsm"}
        )
        if source_path.is_dir()
        else [source_path]
    )
    periods: set[tuple[int, int]] = set()
    for file_path in paths:
        frame = e5.load_input(file_path)
        date_col = e5.resolve_column(frame, "", e5.DATE_COLUMN_ALIASES)
        periods.update(e5.input_month_periods(frame, date_col))
    return sorted(periods)


def _publish_e05(path: Path) -> None:
    updater = _import_from_program("invalid_lookup_db_update", E5_ROOT)
    monthly = updater.aggregate_invalid_lookup_workbook(path)
    output_periods = {
        (int(row["year"]), int(row["month"])) for row in monthly
    }
    input_periods = _e05_input_months()
    no_output_rows = [
        {
            "year": year,
            "month": month,
            "total_count": 0,
            "total_amount": 0,
            "status": "no_output",
            "notes": "No E05 output rows for this month in the input files",
        }
        for year, month in input_periods
        if (year, month) not in output_periods
    ]
    if monthly or no_output_rows:
        updater.upsert_invalid_lookup_monthly(
            [*monthly, *no_output_rows],
            PLAZA_IDENTIFIER.strip(),
            exception_type_id=5,
        )
    else:
        print("E05: no output or input months were found for metrics.")
    if monthly:
        _upload_final_output(
            path,
            5,
            [(int(row["year"]), int(row["month"])) for row in monthly],
        )


def _e06_input_months() -> list[tuple[int, int]]:
    e6 = _import_from_program("E6_main", E6_ROOT)
    e6.ETC_INPUT_FOLDER = str(_configured_path(E06_ETC_FOLDER, "E06_ETC_FOLDER"))
    e6.VRN_INPUT_FOLDER = str(_configured_path(E06_VRN_FOLDER, "E06_VRN_FOLDER"))
    with tempfile.TemporaryDirectory(prefix="e06_input_months_") as temp_dir:
        old_output_dir = e6.OUTPUT_DIR
        try:
            e6.OUTPUT_DIR = Path(temp_dir)
            config = e6.load_config()
            _frame, periods, _merged_path = e6.load_etc_from_folder(
                "uploaded rates workbook", config
            )
            return periods
        finally:
            e6.OUTPUT_DIR = old_output_dir


def _publish_e06(path: Path) -> None:
    metrics = _import_from_program("e6_db_update", E6_ROOT)
    e6 = _import_from_program("E6_main", E6_ROOT)
    frame = pd.read_excel(path, dtype=object)
    date_aliases = ["read_datetime", "Reader Read Time", "Date & Time"]
    loss_aliases = ["Loss"]
    rows = metrics.aggregate_monthly_positive_loss(
        frame,
        tag_date_aliases=date_aliases,
        loss_aliases=loss_aliases,
    )
    if rows:
        metrics.update_db_from_rows(rows, PLAZA_IDENTIFIER.strip(), exception_type_id=6)

    output_periods = e6.month_periods_from_dataframe(frame, date_aliases)
    input_periods = _e06_input_months()
    no_output_rows = [
        {
            "year": year,
            "month": month,
            "total_count": 0,
            "total_amount": 0,
            "status": "no_output",
            "notes": "No E06 output rows for this month in the input files",
        }
        for year, month in input_periods
        if (year, month) not in set(output_periods)
    ]
    if no_output_rows:
        metrics.update_db_from_rows(
            no_output_rows,
            PLAZA_IDENTIFIER.strip(),
            exception_type_id=6,
        )
    if output_periods:
        _upload_final_output(path, 6, output_periods)


def main() -> int:
    if not PLAZA_IDENTIFIER.strip():
        raise ValueError("Set PLAZA_IDENTIFIER in the CONFIGURATION section.")
    query = QUERY_TO_RUN.strip().upper()
    if query not in {"E04", "E05", "E06"}:
        raise ValueError("Set QUERY_TO_RUN to exactly one of: E04, E05, E06.")
    before_rates = _configured_path(RATES_BEFORE_CUTOFF, "RATES_BEFORE_CUTOFF")
    after_rates = _configured_path(RATES_FROM_CUTOFF, "RATES_FROM_CUTOFF")
    assert before_rates and after_rates
    if not OUTPUT_ROOT.exists():
        OUTPUT_ROOT.mkdir(parents=True)
    print(
        f"Local rate-period run for plaza {PLAZA_IDENTIFIER}; "
        f"cutoff={RATE_CUTOFF.isoformat()}. Publishing the combined result only.",
        flush=True,
    )

    with tempfile.TemporaryDirectory(prefix="rate_period_work_", dir=OUTPUT_ROOT) as work:
        work_root = Path(work)
        if query == "E04":
            print("E04: starting before-cutoff rate run…", flush=True)
            early = _run_e04("before", before_rates, work_root / "E04" / "before")
            print("E04: starting from-cutoff rate run…", flush=True)
            late = _run_e04("after", after_rates, work_root / "E04" / "after")
            _combine_single_sheet(
                early,
                late,
                OUTPUT_ROOT / "E04_combined.xlsx",
                ("End Effective Date", "Pass End Date", "End Date", "Valid To"),
                "E04",
            )
            _publish_e04(OUTPUT_ROOT / "E04_combined.xlsx")
        elif query == "E05":
            print("E05: starting before-cutoff rate run…", flush=True)
            early = _run_e05("before", before_rates, work_root / "E05" / "before")
            print("E05: starting from-cutoff rate run…", flush=True)
            late = _run_e05("after", after_rates, work_root / "E05" / "after")
            _combine_e05(early, late, OUTPUT_ROOT / "E05_combined.xlsx")
            _publish_e05(OUTPUT_ROOT / "E05_combined.xlsx")
        elif query == "E06":
            print("E06: starting before-cutoff rate run…", flush=True)
            early = _run_e06("before", before_rates, work_root / "E06" / "before")
            print("E06: starting from-cutoff rate run…", flush=True)
            late = _run_e06("after", after_rates, work_root / "E06" / "after")
            _combine_single_sheet(
                early,
                late,
                OUTPUT_ROOT / "E06_combined.xlsx",
                ("read_datetime", "Reader Read Time", "Date & Time"),
                "E06",
            )
            _publish_e06(OUTPUT_ROOT / "E06_combined.xlsx")
    print(f"\nFinished {query}. Combined local workbook is under: {OUTPUT_ROOT}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
