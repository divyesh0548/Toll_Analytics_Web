"""Publish manually generated Classwise Annexure workbooks.

Edit the settings below, then run:

    conda activate toll
    python local_tools/upload_classwise_annexures.py

Preview first with DRY_RUN = True. Set it to False only after checking the
plaza, exception IDs, files, and month labels printed by the preview.
"""

from __future__ import annotations

import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
EXEMPT_SCRIPT_DIR = (
    REPO_ROOT
    / "Exeption Programs"
    / "Exemptio query E1-2-3-13-14"
    / "Scripts"
    / "Excempy_Query"
)
for import_path in (REPO_ROOT / "Exeption Programs", EXEMPT_SCRIPT_DIR):
    if str(import_path) not in sys.path:
        sys.path.insert(0, str(import_path))

from sync_exception_metrics import (  # noqa: E402
    collect_exception_metrics,
    sync_exception_metrics_from_folder,
    upload_annexure_exception_outputs,
)
import sync_exception_metrics as annexure_sync  # noqa: E402


# ---------------------------------------------------------------------------
# Edit these values for the manual run.
# ---------------------------------------------------------------------------
# OUTPUT_FOLDER = (
#     REPO_ROOT
#     / "Exeption Programs"
#     / "Exemptio query E1-2-3-13-14"
#     / "Classwise annexure"
# )

OUTPUT_FOLDER = "C:\\Divyesh\\Toll Analytics Dashboard\\Exeption Programs\\Exemptio query E1-2-3-13-14\\Classwise annexure"

# Paste the plaza_identifier UUID from the website's plaza record here.
PLAZA_IDENTIFIER = "501d2c27-3630-4ddd-a375-03e61f0fd4d6"

# File name -> audit exception type ID. Types 1 and 13 each have two files;
# their metrics are added together per month while both files are uploaded.
EXCEPTION_FILE_MAP = {
    1: ("LNC CT.xlsx", "LNC FT.xlsx"),
    2: ("NLNC.xlsx",),
    3: ("commercial.xlsx",),
    13: ("govt etc + exmpt.xlsx", "multiple cat others + exmpt.xlsx"),
    14: ("multipe class.xlsx",),
}

# True only previews; it does not change DB metrics or upload files.
DRY_RUN = False


def main() -> int:
    folder = Path(OUTPUT_FOLDER).expanduser().resolve()
    identifier = str(PLAZA_IDENTIFIER or "").strip()
    if not identifier:
        print("Set PLAZA_IDENTIFIER near the top of this script.", file=sys.stderr)
        return 2
    if not folder.is_dir():
        print(f"Output folder does not exist: {folder}", file=sys.stderr)
        return 2

    annexure_sync.EXCEPTION_FILE_MAP = {
        int(exception_type_id): tuple(str(name) for name in filenames)
        for exception_type_id, filenames in EXCEPTION_FILE_MAP.items()
    }

    print(f"Folder: {folder}")
    print(f"Plaza identifier: {identifier}")
    print(f"Dry run: {DRY_RUN}")

    if DRY_RUN:
        metrics = collect_exception_metrics(folder)
        print("\nMetric preview (exception type, month, count, amount):")
        for exception_type_id, month_map in sorted(metrics.items()):
            for (month, year), values in sorted(month_map.items()):
                print(
                    f"  E{exception_type_id:02d} | {year}-{month:02d} | "
                    f"{int(values['count'])} | {float(values['amount']):.2f}"
                )

        print("\nS3/output-table preview:")
        ok, message = upload_annexure_exception_outputs(
            folder,
            identifier,
            dry_run=True,
        )
        print(message)
        return 0 if ok else 1

    ok, message = sync_exception_metrics_from_folder(
        folder,
        plaza_identifier=identifier,
        upload_outputs=True,
        upload_dry_run=False,
    )
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
