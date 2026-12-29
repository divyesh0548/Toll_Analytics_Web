"""Monthly exception inputs + one-click pipeline batch APIs."""

from __future__ import annotations

from flask import Blueprint, jsonify, request
from werkzeug.utils import secure_filename

from app.extensions import db
from app.models.exception_job import ExceptionJobFile
from app.models.exception_pipeline import (
    ExceptionPipelineBatch,
    ExceptionPipelineInputSet,
    PlazaMonthlyExceptionInput,
)
from app.models.plaza import Plaza
from app.models.plaza_reference_file import PlazaReferenceFile
from app.services.auth_tokens import deny_viewer_writes, get_current_user
from app.services.exception_job_s3 import (
    bucket_name,
    delete_object,
    head_object_size,
    input_range_key_prefix,
    monthly_input_key_prefix,
    presign_input_range_put_upload,
    presign_monthly_put_upload,
    s3_client,
)
from app.services.exception_pipeline_service import (
    cancel_batch,
    create_batch,
    input_set_status,
    plaza_period_coverage,
    period_status,
    resume_interrupted_batch,
    start_batch,
)
from app.services.exception_program_catalog import (
    load_pipeline_plaza_keys,
    load_plaza_identifier_to_pipeline_key,
)
from app.services.pipeline_dependency_catalog import (
    list_monthly_input_slots,
    list_pipeline_programs,
)
from app.utils.api_log import log_fail, log_ok

exception_pipeline_bp = Blueprint("exception_pipeline", __name__)

_USER_SLOTS = {s["key"] for s in list_monthly_input_slots(include_system=False)}


@exception_pipeline_bp.before_request
def _require_auth():
    if not get_current_user():
        log_fail("exception_pipeline: auth required")
        return {"error": "Authentication required"}, 401
    denied = deny_viewer_writes()
    if denied:
        log_fail("exception_pipeline: viewer write blocked")
        return denied


@exception_pipeline_bp.get("/catalog")
def pipeline_catalog():
    log_ok("exception pipeline catalog")
    return jsonify(
        {
            "input_slots": list_monthly_input_slots(include_system=True),
            "programs": list_pipeline_programs(),
            "pipeline_plaza_keys": load_pipeline_plaza_keys(),
            "plaza_identifier_to_pipeline_key": load_plaza_identifier_to_pipeline_key(),
        }
    )


def _flag(name: str, default: bool = True) -> bool:
    raw = request.args.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@exception_pipeline_bp.get("/period")
def get_period():
    plaza_identifier = (request.args.get("plaza_identifier") or "").strip()
    try:
        year = int(request.args.get("year") or 0)
        month = int(request.args.get("month") or 0)
    except ValueError:
        return jsonify({"error": "year and month must be integers"}), 400
    if not plaza_identifier:
        return jsonify({"error": "plaza_identifier is required"}), 400
    if not (1990 <= year <= 2100 and 1 <= month <= 12):
        return jsonify({"error": "Invalid year/month"}), 400
    if Plaza.query.filter_by(plaza_identifier=plaza_identifier).first() is None:
        return jsonify({"error": "Plaza not found"}), 404
    prune_missing = _flag("prune_missing", True)
    include_scrape_preview = _flag("include_scrape_preview", True)
    log_ok(
        f"pipeline period {plaza_identifier} {year}-{month:02d} "
        f"prune={int(prune_missing)} scrape={int(include_scrape_preview)}"
    )
    return jsonify(
        period_status(
            plaza_identifier,
            year,
            month,
            prune_missing=prune_missing,
            include_scrape_preview=include_scrape_preview,
        )
    )


@exception_pipeline_bp.get("/periods")
def get_period_coverage():
    plaza_identifier = (request.args.get("plaza_identifier") or "").strip()
    if not plaza_identifier:
        return jsonify({"error": "plaza_identifier is required"}), 400
    if Plaza.query.filter_by(plaza_identifier=plaza_identifier).first() is None:
        return jsonify({"error": "Plaza not found"}), 404
    periods = plaza_period_coverage(plaza_identifier)
    log_ok(f"pipeline period coverage {plaza_identifier} periods={len(periods)}")
    return jsonify({"plaza_identifier": plaza_identifier, "periods": periods})


@exception_pipeline_bp.get("/input-ranges")
def list_input_ranges():
    plaza_identifier = (request.args.get("plaza_identifier") or "").strip()
    if not plaza_identifier:
        return jsonify({"error": "plaza_identifier is required"}), 400
    if Plaza.query.filter_by(plaza_identifier=plaza_identifier).first() is None:
        return jsonify({"error": "Plaza not found"}), 404
    rows = (
        ExceptionPipelineInputSet.query.filter_by(plaza_identifier=plaza_identifier)
        .order_by(ExceptionPipelineInputSet.created_at.desc(), ExceptionPipelineInputSet.id.desc())
        .limit(200)
        .all()
    )
    ranges = []
    for input_set in rows:
        payload = input_set.to_dict()
        payload["file_count"] = len(input_set.files)
        payload["slots"] = sorted({str(file.slot) for file in input_set.files if file.slot})
        ranges.append(payload)
    return jsonify({"plaza_identifier": plaza_identifier, "ranges": ranges})


@exception_pipeline_bp.post("/input-ranges")
def create_input_range():
    body = request.get_json(silent=True) or {}
    plaza_identifier = str(body.get("plaza_identifier") or "").strip()
    try:
        start_year = int(body.get("start_year") or 0)
        start_month = int(body.get("start_month") or 0)
        end_year = int(body.get("end_year") or 0)
        end_month = int(body.get("end_month") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Start and end year/month values are required"}), 400
    start_number = start_year * 12 + start_month - 1
    end_number = end_year * 12 + end_month - 1
    if not plaza_identifier:
        return jsonify({"error": "plaza_identifier is required"}), 400
    if not (1990 <= start_year <= 2100 and 1990 <= end_year <= 2100):
        return jsonify({"error": "Invalid range year"}), 400
    if not (1 <= start_month <= 12 and 1 <= end_month <= 12):
        return jsonify({"error": "Invalid range month"}), 400
    if end_number < start_number:
        return jsonify({"error": "Range end must be on or after its start"}), 400
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first()
    if plaza is None:
        return jsonify({"error": "Plaza not found"}), 404
    user = get_current_user()
    input_set = ExceptionPipelineInputSet(
        plaza_identifier=plaza_identifier,
        start_year=start_year,
        start_month=start_month,
        end_year=end_year,
        end_month=end_month,
        display_name=str(body.get("display_name") or "").strip() or None,
        created_by_user_id=getattr(user, "id", None),
    )
    db.session.add(input_set)
    db.session.commit()
    log_ok(f"created input range {input_set.input_set_uuid} {input_set.range_label}")
    return jsonify({"input_range": input_set.to_dict()}), 201


@exception_pipeline_bp.get("/input-ranges/<input_set_uuid>")
def get_input_range(input_set_uuid: str):
    try:
        data = input_set_status(input_set_uuid, include_scrape_preview=_flag("include_scrape_preview", True))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    return jsonify(data)


@exception_pipeline_bp.post("/input-ranges/<input_set_uuid>/files/presign")
def presign_input_range_file(input_set_uuid: str):
    input_set = ExceptionPipelineInputSet.query.filter_by(
        input_set_uuid=input_set_uuid
    ).first()
    if input_set is None:
        return jsonify({"error": "Uploaded month range not found"}), 404
    body = request.get_json(silent=True) or {}
    slot = str(body.get("slot") or "").strip()
    file_name = str(body.get("file_name") or "").strip()
    content_type = str(body.get("content_type") or "").strip() or None
    try:
        file_size = int(body.get("file_size_bytes") or 0)
    except (TypeError, ValueError):
        file_size = 0
    if slot not in _USER_SLOTS:
        return jsonify({"error": "Choose a valid input slot"}), 400
    if not file_name or file_size <= 0:
        return jsonify({"error": "file_name and file_size_bytes are required"}), 400
    plaza = input_set.plaza
    signed = presign_input_range_put_upload(
        plaza_name=(plaza.plaza_name if plaza else input_set.plaza_identifier),
        input_set_uuid=input_set.input_set_uuid,
        slot=slot,
        original_file_name=file_name,
        content_type=content_type,
    )
    return jsonify(
        {
            **signed,
            "input_set_uuid": input_set.input_set_uuid,
            "slot": slot,
            "original_file_name": file_name,
            "file_size_bytes": file_size,
        }
    )


@exception_pipeline_bp.post("/input-ranges/<input_set_uuid>/files/complete")
def complete_input_range_file(input_set_uuid: str):
    input_set = ExceptionPipelineInputSet.query.filter_by(
        input_set_uuid=input_set_uuid
    ).first()
    if input_set is None:
        return jsonify({"error": "Uploaded month range not found"}), 404
    body = request.get_json(silent=True) or {}
    slot = str(body.get("slot") or "").strip()
    s3_key = str(body.get("s3_key") or "").strip()
    file_url = str(body.get("file_url") or "").strip()
    original_name = str(body.get("original_file_name") or "").strip()
    content_type = str(body.get("content_type") or "").strip() or None
    try:
        file_size = int(body.get("file_size_bytes") or 0)
    except (TypeError, ValueError):
        file_size = 0
    if slot not in _USER_SLOTS:
        return jsonify({"error": "Choose a valid input slot"}), 400
    if not s3_key or not original_name:
        return jsonify({"error": "s3_key and original_file_name are required"}), 400
    plaza = input_set.plaza
    prefix = input_range_key_prefix(
        plaza_name=(plaza.plaza_name if plaza else input_set.plaza_identifier),
        input_set_uuid=input_set.input_set_uuid,
    )
    if not s3_key.startswith(prefix):
        return jsonify({"error": "s3_key does not belong to this month range"}), 400
    size = head_object_size(s3_key)
    if size is None:
        return jsonify({"error": "S3 object not found after upload"}), 400
    row = PlazaMonthlyExceptionInput(
        plaza_identifier=input_set.plaza_identifier,
        year=int(input_set.start_year),
        month=int(input_set.start_month),
        input_set_id=input_set.id,
        slot=slot,
        original_file_name=secure_filename(original_name) or original_name,
        s3_key=s3_key,
        file_url=file_url or f"s3://{s3_key}",
        file_size_bytes=size or file_size,
        content_type=content_type,
        source="upload",
    )
    db.session.add(row)
    db.session.commit()
    log_ok(f"input range file complete id={row.id} slot={slot} range={input_set.input_set_uuid}")
    return jsonify({"file": row.to_dict(), "range": input_set_status(input_set_uuid, include_scrape_preview=False)})


@exception_pipeline_bp.post("/input-ranges/<input_set_uuid>/attach-reference")
def attach_input_range_reference(input_set_uuid: str):
    """Select an existing plaza Rates workbook for this saved input range."""
    input_set = ExceptionPipelineInputSet.query.filter_by(
        input_set_uuid=input_set_uuid
    ).first()
    if input_set is None:
        return jsonify({"error": "Uploaded month range not found"}), 404

    body = request.get_json(silent=True) or {}
    try:
        reference_id = int(body.get("reference_id") or 0)
    except (TypeError, ValueError):
        reference_id = 0
    if not reference_id:
        return jsonify({"error": "reference_id is required"}), 400

    reference = PlazaReferenceFile.query.filter_by(
        id=reference_id,
        plaza_identifier=input_set.plaza_identifier,
        kind="rates",
    ).first()
    if reference is None:
        return jsonify({"error": "Rates file not found for this plaza"}), 404

    existing = PlazaMonthlyExceptionInput.query.filter_by(
        input_set_id=input_set.id,
        slot="rates",
    ).first()
    if existing is not None:
        return jsonify({"error": "A Rates file is already attached to this range"}), 409

    row = PlazaMonthlyExceptionInput(
        plaza_identifier=input_set.plaza_identifier,
        year=int(input_set.start_year),
        month=int(input_set.start_month),
        input_set_id=input_set.id,
        slot="rates",
        original_file_name=reference.original_file_name,
        s3_key=reference.s3_key,
        file_url=f"s3://{reference.s3_key}",
        file_size_bytes=reference.file_size_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        source="reference",
    )
    db.session.add(row)
    db.session.commit()
    log_ok(
        f"attached Rates reference id={reference.id} to input range {input_set_uuid}"
    )
    return jsonify(
        {
            "file": row.to_dict(),
            "range": input_set_status(input_set_uuid, include_scrape_preview=False),
        }
    ), 201


@exception_pipeline_bp.post("/inputs/presign")
def presign_monthly_input():
    body = request.get_json(silent=True) or {}
    plaza_identifier = str(body.get("plaza_identifier") or "").strip()
    slot = str(body.get("slot") or "").strip()
    file_name = str(body.get("file_name") or "").strip()
    content_type = str(body.get("content_type") or "").strip() or None
    try:
        year = int(body.get("year") or 0)
        month = int(body.get("month") or 0)
        file_size = int(body.get("file_size_bytes") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "year, month, file_size_bytes must be integers"}), 400

    if not plaza_identifier or slot not in _USER_SLOTS:
        return jsonify({"error": "plaza_identifier and a user-upload slot are required"}), 400
    if not (1990 <= year <= 2100 and 1 <= month <= 12):
        return jsonify({"error": "Invalid year/month"}), 400
    if not file_name or file_size <= 0:
        return jsonify({"error": "file_name and file_size_bytes are required"}), 400

    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first()
    if plaza is None:
        return jsonify({"error": "Plaza not found"}), 404

    signed = presign_monthly_put_upload(
        plaza_name=plaza.plaza_name or plaza_identifier,
        year=year,
        month=month,
        slot=slot,
        original_file_name=file_name,
        content_type=content_type,
    )
    log_ok(f"pipeline input presign {plaza_identifier} {year}-{month:02d} slot={slot}")
    return jsonify(
        {
            **signed,
            "plaza_identifier": plaza_identifier,
            "year": year,
            "month": month,
            "slot": slot,
            "original_file_name": file_name,
            "file_size_bytes": file_size,
        }
    )


@exception_pipeline_bp.post("/inputs/complete")
def complete_monthly_input():
    body = request.get_json(silent=True) or {}
    plaza_identifier = str(body.get("plaza_identifier") or "").strip()
    slot = str(body.get("slot") or "").strip()
    s3_key = str(body.get("s3_key") or "").strip()
    file_url = str(body.get("file_url") or "").strip()
    original_file_name = str(body.get("original_file_name") or "").strip()
    content_type = str(body.get("content_type") or "").strip() or None
    try:
        year = int(body.get("year") or 0)
        month = int(body.get("month") or 0)
        file_size = int(body.get("file_size_bytes") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "year, month, file_size_bytes must be integers"}), 400

    if not plaza_identifier or slot not in _USER_SLOTS:
        return jsonify({"error": "plaza_identifier and a user-upload slot are required"}), 400
    if not s3_key or not original_file_name:
        return jsonify({"error": "s3_key and original_file_name are required"}), 400

    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first()
    if plaza is None:
        return jsonify({"error": "Plaza not found"}), 404

    allowed = monthly_input_key_prefix(
        plaza_name=plaza.plaza_name or plaza_identifier,
        year=year,
        month=month,
    )
    if not s3_key.startswith(allowed):
        return jsonify({"error": "s3_key does not belong to this plaza/period"}), 400

    size = head_object_size(s3_key)
    if size is None:
        return jsonify({"error": "S3 object not found after upload"}), 400

    row = PlazaMonthlyExceptionInput(
        plaza_identifier=plaza_identifier,
        year=year,
        month=month,
        slot=slot,
        original_file_name=original_file_name,
        s3_key=s3_key,
        file_url=file_url
        or f"s3://{s3_key}",
        file_size_bytes=size if size is not None else file_size,
        content_type=content_type,
        source="upload",
    )
    db.session.add(row)
    db.session.commit()
    log_ok(f"pipeline input complete id={row.id} slot={slot}")
    return jsonify(
        {
            "file": row.to_dict(),
            "period": period_status(
                plaza_identifier,
                year,
                month,
                prune_missing=False,
                include_scrape_preview=False,
            ),
        }
    )


@exception_pipeline_bp.get("/inputs/<int:file_id>/download")
def download_monthly_input(file_id: int):
    """Presigned GET URL for a monthly File Upload input (upload, IDR, or auto)."""
    row = PlazaMonthlyExceptionInput.query.get(file_id)
    if row is None:
        return jsonify({"error": "File not found"}), 404
    s3_key = str(row.s3_key or "").strip()
    if not s3_key:
        return jsonify({"error": "File has no storage key"}), 404
    file_name = (
        secure_filename(str(row.original_file_name or "").strip()) or f"file_{file_id}"
    )
    try:
        url = s3_client().generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket_name(),
                "Key": s3_key,
                "ResponseContentDisposition": f'attachment; filename="{file_name}"',
            },
            ExpiresIn=3600,
        )
    except Exception as exc:  # noqa: BLE001
        log_fail(f"pipeline input download presign failed: {exc}")
        return jsonify({"error": str(exc)}), 500
    log_ok(f"pipeline input download id={file_id}")
    return jsonify(
        {
            "download_url": url,
            "file_name": row.original_file_name or file_name,
            "slot": row.slot,
            "source": row.source,
        }
    )


@exception_pipeline_bp.delete("/inputs/<int:file_id>")
def delete_monthly_input(file_id: int):
    row = PlazaMonthlyExceptionInput.query.get(file_id)
    if row is None:
        return jsonify({"error": "File not found"}), 404
    if row.source == "pipeline_output":
        return jsonify({"error": "System-produced files cannot be deleted here"}), 409
    plaza_identifier = row.plaza_identifier
    year, month = row.year, row.month
    s3_key = row.s3_key
    source = row.source
    db.session.delete(row)
    db.session.commit()
    # A selected plaza reference is shared with other jobs; deleting its link
    # from a range must not delete the shared Rates object from S3.
    job_still_uses_object = bool(
        s3_key and ExceptionJobFile.query.filter_by(s3_key=s3_key).first()
    )
    if s3_key and source != "reference" and not job_still_uses_object:
        try:
            delete_object(s3_key)
        except Exception:  # noqa: BLE001
            pass
    log_ok(f"pipeline input deleted id={file_id}")
    return jsonify(
        {
            "ok": True,
            "period": period_status(
                plaza_identifier,
                year,
                month,
                prune_missing=False,
                include_scrape_preview=False,
            ),
        }
    )


@exception_pipeline_bp.post("/batches")
def create_pipeline_batch():
    body = request.get_json(silent=True) or {}
    plaza_identifier = str(body.get("plaza_identifier") or "").strip()
    display_name = str(body.get("display_name") or "").strip()
    pipeline_plaza_key = str(body.get("pipeline_plaza_key") or "").strip() or None
    codes = body.get("program_codes") or []
    if not isinstance(codes, list):
        return jsonify({"error": "program_codes must be a list"}), 400
    # Empty list is allowed when VRN/ETC are present (analytics-only batch).
    input_set_uuid = str(body.get("input_set_uuid") or "").strip() or None
    try:
        year = int(body.get("year") or 0) if not input_set_uuid else None
        month = int(body.get("month") or 0) if not input_set_uuid else None
    except (TypeError, ValueError):
        return jsonify({"error": "year and month must be integers"}), 400
    if len(display_name) > 160:
        return jsonify({"error": "Run name must be 160 characters or fewer."}), 400
    continue_on_failure = bool(body.get("continue_on_failure", True))
    run_analytics = bool(body.get("run_analytics", True))
    user = get_current_user()
    try:
        batch = create_batch(
            plaza_identifier=plaza_identifier,
            year=year,
            month=month,
            input_set_uuid=input_set_uuid,
            program_codes=[str(c).strip() for c in codes if str(c).strip()],
            e15_match_max_hours=body.get("e15_match_max_hours"),
            display_name=display_name or None,
            pipeline_plaza_key=pipeline_plaza_key,
            continue_on_failure=continue_on_failure,
            run_analytics=run_analytics,
            created_by_user_id=getattr(user, "id", None),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    log_ok(f"pipeline batch created {batch.batch_uuid}")
    return jsonify({"batch": batch.to_dict()}), 201


@exception_pipeline_bp.post("/batches/<batch_uuid>/start")
def start_pipeline_batch(batch_uuid: str):
    body = request.get_json(silent=True) or {}
    run_analytics = bool(body.get("run_analytics", True))
    try:
        batch = start_batch(batch_uuid, run_analytics=run_analytics)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    log_ok(f"pipeline batch started {batch_uuid} analytics={run_analytics}")
    return jsonify({"batch": batch.to_dict()})


@exception_pipeline_bp.post("/batches/<batch_uuid>/stop")
def stop_pipeline_batch(batch_uuid: str):
    try:
        batch = cancel_batch(batch_uuid)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    log_ok(f"pipeline batch stopped {batch_uuid}")
    return jsonify({"batch": batch.to_dict()})


@exception_pipeline_bp.post("/batches/<batch_uuid>/resume-interrupted")
def resume_pipeline_batch(batch_uuid: str):
    try:
        batch = resume_interrupted_batch(batch_uuid)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    log_ok(f"pipeline batch resumed {batch_uuid}")
    return jsonify({"batch": batch.to_dict()})


@exception_pipeline_bp.get("/batches/<batch_uuid>")
def get_pipeline_batch(batch_uuid: str):
    batch = ExceptionPipelineBatch.query.filter_by(batch_uuid=batch_uuid).first()
    if batch is None:
        return jsonify({"error": "Batch not found"}), 404
    return jsonify({"batch": batch.to_dict()})


@exception_pipeline_bp.get("/batches")
def list_pipeline_batches():
    plaza_identifier = (request.args.get("plaza_identifier") or "").strip()
    q = ExceptionPipelineBatch.query
    if plaza_identifier:
        q = q.filter_by(plaza_identifier=plaza_identifier)
    rows = q.order_by(ExceptionPipelineBatch.id.desc()).limit(50).all()
    return jsonify({"batches": [b.to_dict() for b in rows]})
