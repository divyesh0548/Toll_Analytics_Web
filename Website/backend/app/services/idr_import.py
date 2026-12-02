"""Import IDR documents into File Upload monthly input slots."""

from __future__ import annotations

from pathlib import Path

from app.extensions import db
from app.models.exception_pipeline import PlazaMonthlyExceptionInput
from app.models.plaza import Plaza
from app.services.exception_job_s3 import upload_monthly_bytes
from app.services.exception_pipeline_service import period_status
from app.services.idr_client import IdrClientError, download_document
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
        existing = PlazaMonthlyExceptionInput.query.filter_by(
            plaza_identifier=plaza_identifier,
            year=int(year),
            month=int(month),
            idr_document_id=doc_id,
        ).first()
        if existing is not None:
            skipped.append(existing.to_dict())
            continue
        try:
            body, file_name, content_type = download_document(doc_id)
        except IdrClientError as exc:
            errors.append(f"Document {doc_id}: {exc}")
            continue

        original_name = Path(str(raw.get("file_name") or file_name)).name
        if not original_name:
            original_name = f"idr_{doc_id}.bin"

        try:
            stored = upload_monthly_bytes(
                body=body,
                plaza_name=plaza.plaza_name or plaza_identifier,
                year=int(year),
                month=int(month),
                slot=slot,
                original_file_name=original_name,
                content_type=content_type,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Document {doc_id}: could not store file ({exc})")
            continue

        row = PlazaMonthlyExceptionInput(
            plaza_identifier=plaza_identifier,
            year=int(year),
            month=int(month),
            slot=slot,
            original_file_name=original_name,
            s3_key=stored["s3_key"],
            file_url=stored["file_url"],
            file_size_bytes=stored.get("file_size_bytes") or len(body),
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
        "period": period_status(
            plaza_identifier,
            int(year),
            int(month),
            prune_missing=False,
            include_scrape_preview=False,
        ),
    }


def import_idr_documents_to_job(
    *,
    job_uuid: str,
    items: list[dict],
) -> dict:
    """Download selected IDR documents and attach them directly to a separate job."""
    from app.models.exception_job import ExceptionJob, ExceptionJobFile
    from app.services.exception_job_s3 import upload_bytes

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
        try:
            body, file_name, content_type = download_document(doc_id)
        except IdrClientError as exc:
            errors.append(f"Document {doc_id}: {exc}")
            continue

        original_name = Path(str(raw.get("file_name") or file_name)).name
        if not original_name:
            original_name = f"idr_{doc_id}.bin"
        try:
            stored = upload_bytes(
                body=body,
                plaza_name=plaza.plaza_name or job.plaza_identifier,
                job_uuid=job.job_uuid,
                slot=slot,
                original_file_name=original_name,
                content_type=content_type,
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"Document {doc_id}: could not store file ({exc})")
            continue

        row = ExceptionJobFile(
            job_id=job.id,
            slot=slot,
            original_file_name=original_name,
            s3_key=stored["s3_key"],
            file_url=stored.get("file_url"),
            file_size_bytes=stored.get("file_size_bytes") or len(body),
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
