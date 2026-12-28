"""Import IDR documents into File Upload monthly input slots."""

from __future__ import annotations

import tempfile
from pathlib import Path

from app.extensions import db
from app.models.exception_pipeline import (
    ExceptionPipelineInputSet,
    PlazaMonthlyExceptionInput,
)
from app.models.plaza import Plaza
from app.services.exception_job_s3 import (
    upload_input_range_stream,
    upload_monthly_stream,
    upload_stream,
)
from app.services.exception_pipeline_service import input_set_status, period_status
from app.services.idr_client import download_document_to_file
from app.services.pipeline_dependency_catalog import list_monthly_input_slots

_USER_SLOTS = {
    str(slot["key"])
    for slot in list_monthly_input_slots(include_system=False)
}


def import_idr_documents(
    *,
    plaza_identifier: str,
    year: int,
    month: int,
    input_set_uuid: str | None = None,
    items: list[dict],
) -> dict:
    """
    Download selected IDR documents and attach them to the Toll File Upload
    period (plaza_identifier + year + month). Each item needs document_id + slot.
    """
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first()
    if plaza is None:
        raise ValueError("Plaza not found")
    if not (1990 <= int(year) <= 2100 and 1 <= int(month) <= 12):
        raise ValueError("Invalid year/month")
    if not items:
        raise ValueError("Select at least one IDR document")

    input_set = None
    if input_set_uuid:
        input_set = ExceptionPipelineInputSet.query.filter_by(
            input_set_uuid=str(input_set_uuid).strip(),
            plaza_identifier=plaza_identifier,
        ).first()
        if input_set is None:
            raise ValueError("Uploaded month range not found for this plaza")
        start_month = int(input_set.start_year) * 12 + int(input_set.start_month) - 1
        end_month = int(input_set.end_year) * 12 + int(input_set.end_month) - 1
        selected_month = int(year) * 12 + int(month) - 1
        if not start_month <= selected_month <= end_month:
            raise ValueError("Selected IDR month is outside the saved input range")

    created: list[dict] = []
    skipped: list[dict] = []
    errors: list[str] = []

    for raw in items:
        document_id = raw.get("document_id")
        slot = str(raw.get("slot") or "").strip()
        try:
            doc_id = int(document_id)
        except (TypeError, ValueError):
            errors.append(f"Invalid document id: {document_id!r}")
            continue
        if slot not in _USER_SLOTS:
            errors.append(f"Document {doc_id}: choose a File Upload slot")
            continue
        existing_query = PlazaMonthlyExceptionInput.query.filter_by(
            plaza_identifier=plaza_identifier,
            idr_document_id=doc_id,
        )
        if input_set is not None:
            existing_query = existing_query.filter_by(input_set_id=input_set.id)
        else:
            existing_query = existing_query.filter_by(
                year=int(year), month=int(month)
            )
        existing = existing_query.first()
        if existing is not None:
            skipped.append(existing.to_dict())
            continue
        original_name = Path(
            str(raw.get("file_name") or f"idr_{doc_id}.bin").replace("\\", "/")
        ).name
        if not original_name:
            original_name = f"idr_{doc_id}.bin"

        try:
            with tempfile.TemporaryFile(mode="w+b") as downloaded:
                content_type, file_size = download_document_to_file(doc_id, downloaded)
                if input_set is not None:
                    stored = upload_input_range_stream(
                        fileobj=downloaded,
                        plaza_name=plaza.plaza_name or plaza_identifier,
                        input_set_uuid=input_set.input_set_uuid,
                        slot=slot,
                        original_file_name=original_name,
                        content_type=content_type,
                    )
                else:
                    stored = upload_monthly_stream(
                        fileobj=downloaded,
                        plaza_name=plaza.plaza_name or plaza_identifier,
                        year=int(year),
                        month=int(month),
                        slot=slot,
                        original_file_name=original_name,
                        content_type=content_type,
                    )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Document {doc_id}: import failed ({exc})")
            continue

        row = PlazaMonthlyExceptionInput(
            plaza_identifier=plaza_identifier,
            year=int(year),
            month=int(month),
            input_set_id=input_set.id if input_set is not None else None,
            slot=slot,
            original_file_name=original_name,
            s3_key=stored["s3_key"],
            file_url=stored["file_url"],
            file_size_bytes=stored.get("file_size_bytes") or file_size,
            content_type=content_type,
            source="idr",
            idr_document_id=doc_id,
        )
        db.session.add(row)
        db.session.flush()
        created.append(row.to_dict())

    if not created and not skipped:
        db.session.rollback()
        raise ValueError(
            "; ".join(errors) if errors else "No documents were imported"
        )

    db.session.commit()
    return {
        "imported": created,
        "skipped": skipped,
        "errors": errors,
        "period": (
            input_set_status(input_set.input_set_uuid, include_scrape_preview=False)
            if input_set is not None
            else period_status(
                plaza_identifier,
                int(year),
                int(month),
                prune_missing=False,
                include_scrape_preview=False,
            )
        ),
    }


def import_idr_documents_to_job(
    *,
    job_uuid: str,
    items: list[dict],
) -> dict:
    """Download selected IDR documents and attach them directly to a separate job."""
    from app.models.exception_job import ExceptionJob, ExceptionJobFile
    from app.services.exception_job_s3 import upload_stream

    job = ExceptionJob.query.filter_by(job_uuid=job_uuid).first()
    if job is None:
        raise ValueError("Exception job not found")
    if job.status not in {"draft", "failed"}:
        raise ValueError("IDR files can only be added to a draft or failed job")
    if not items:
        raise ValueError("Select at least one IDR document")

    plaza = job.plaza
    if plaza is None:
        plaza = Plaza.query.filter_by(plaza_identifier=job.plaza_identifier).first()
    if plaza is None:
        raise ValueError("Plaza not found")

    created: list[dict] = []
    skipped: list[dict] = []
    errors: list[str] = []
    for raw in items:
        document_id = raw.get("document_id")
        slot = str(raw.get("slot") or "").strip()
        try:
            doc_id = int(document_id)
        except (TypeError, ValueError):
            errors.append(f"Invalid document id: {document_id!r}")
            continue
        if not slot:
            errors.append(f"Document {doc_id}: choose an input slot")
            continue
        existing = ExceptionJobFile.query.filter_by(
            job_id=job.id,
            idr_document_id=doc_id,
        ).first()
        if existing is not None:
            skipped.append(existing.to_dict())
            continue
        original_name = Path(
            str(raw.get("file_name") or f"idr_{doc_id}.bin").replace("\\", "/")
        ).name
        if not original_name:
            original_name = f"idr_{doc_id}.bin"
        try:
            with tempfile.TemporaryFile(mode="w+b") as downloaded:
                content_type, file_size = download_document_to_file(doc_id, downloaded)
                stored = upload_stream(
                    fileobj=downloaded,
                    plaza_name=plaza.plaza_name or job.plaza_identifier,
                    job_uuid=job.job_uuid,
                    slot=slot,
                    original_file_name=original_name,
                    content_type=content_type,
                    content_length=file_size,
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Document {doc_id}: import failed ({exc})")
            continue

        row = ExceptionJobFile(
            job_id=job.id,
            slot=slot,
            original_file_name=original_name,
            s3_key=stored["s3_key"],
            file_url=stored.get("file_url"),
            file_size_bytes=stored.get("file_size_bytes") or file_size,
            idr_document_id=doc_id,
        )
        db.session.add(row)
        db.session.flush()
        created.append(row.to_dict())

    if not created and not skipped:
        db.session.rollback()
        raise ValueError(
            "; ".join(errors) if errors else "No documents were imported"
        )
    db.session.commit()
    return {
        "imported": created,
        "skipped": skipped,
        "errors": errors,
        "job": job.to_dict(),
    }
