"""Plaza API routes."""

from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
from pathlib import Path
import json
import os
import tempfile

from flask import Blueprint, jsonify, request, send_file

from app.extensions import db
from app.models.calendar_event import PlazaCalendarEvent
from app.models.plaza import Plaza
from app.models.spv import Spv
from app.models.exception_job import ExceptionJob, ExceptionJobFile
from app.models.exception_pipeline import ExceptionPipelineBatch
from app.services.audit_exceptions import (
    audit_exceptions_workbook,
    build_plaza_audit_exceptions,
)
from app.services.auth_tokens import deny_viewer_writes, get_current_user
from app.services.calendar_events import (
    bulk_upsert_from_upload,
    create_event,
    delete_event,
    list_events,
    parse_upload,
    update_event,
)
from app.utils.api_log import log_fail, log_ok

plazas_bp = Blueprint("plazas", __name__)


@plazas_bp.before_request
def _require_auth():
    if not get_current_user():
        log_fail("plazas: auth required")
        return {"error": "Authentication required"}, 401
    denied = deny_viewer_writes()
    if denied:
        log_fail("plazas: viewer write blocked")
        return denied


def _parse_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid date: {value}") from exc


def _parse_int(value, field_name: str):
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc
    if number < 0:
        raise ValueError(f"{field_name} must be >= 0")
    return number


def _apply_plaza_fields(plaza: Plaza, data: dict) -> None:
    spv_identifier = (data.get("spv_identifier") or "").strip()
    if not spv_identifier:
        raise ValueError("parent SPV is required")
    spv = Spv.query.filter_by(spv_identifier=spv_identifier).first()
    if not spv:
        raise ValueError("selected parent SPV was not found")

    plaza_name = (data.get("plaza_name") or "").strip()
    if not plaza_name:
        raise ValueError("plaza_name is required")

    plaza.spv_identifier = spv_identifier
    plaza.plaza_name = plaza_name
    plaza.plaza_code = (data.get("plaza_code") or "").strip() or None
    plaza.chainage = (data.get("chainage") or "").strip() or None
    plaza.district_state = (data.get("district_state") or "").strip() or None
    plaza.latitude = (data.get("latitude") or "").strip() or None
    plaza.longitude = (data.get("longitude") or "").strip() or None
    plaza.tolling_start_date = _parse_date(data.get("tolling_start_date"))
    plaza.total_lanes = _parse_int(data.get("total_lanes"), "total_lanes")
    plaza.lhs_rhs_split = (data.get("lhs_rhs_split") or "").strip() or None
    plaza.hybrid_etc_only = (data.get("hybrid_etc_only") or "").strip() or None
    plaza.shift_pattern = (data.get("shift_pattern") or "").strip() or None
    plaza.toll_day_cutoff = (data.get("toll_day_cutoff") or "").strip() or None
    plaza.om_contractor = (data.get("om_contractor") or "").strip() or None
    plaza.source_daily_tms_report = (
        (data.get("source_daily_tms_report") or "").strip() or None
    )
    # Free-text event_calendar is deprecated in favor of plaza_calendar_events.
    # Only overwrite when the client still sends the field.
    if "event_calendar" in data:
        plaza.event_calendar = (data.get("event_calendar") or "").strip() or None


@plazas_bp.get("")
def list_plazas():
    spv_identifier = (request.args.get("spv_identifier") or "").strip()
    query = Plaza.query
    if spv_identifier:
        query = query.filter_by(spv_identifier=spv_identifier)
    plazas = query.order_by(Plaza.plaza_name.asc()).all()
    log_ok(f"listed {len(plazas)} plazas")
    return jsonify({"plazas": [p.to_dict() for p in plazas]})


@plazas_bp.get("/<plaza_identifier>")
def get_plaza(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    log_ok(f"fetched plaza {plaza.plaza_name}")
    return jsonify(plaza.to_dict())


@plazas_bp.get("/<plaza_identifier>/audit-exceptions/export")
def plaza_audit_exceptions_export(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    year_raw = (request.args.get("year") or "").strip()
    month_raw = (request.args.get("month") or "").strip()
    metrics_source = (request.args.get("metrics_source") or "manual").strip().lower()
    if metrics_source not in {"manual", "pipeline"}:
        metrics_source = "manual"
    try:
        year = int(year_raw) if year_raw else None
        month = int(month_raw) if month_raw else None
    except ValueError:
        return jsonify({"error": "year and month must be integers"}), 400
    try:
        payload = build_plaza_audit_exceptions(
            plaza.plaza_identifier,
            year=year,
            month=month,
            metrics_source=metrics_source,
        )
        content = audit_exceptions_workbook(payload, plaza_name=plaza.plaza_name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 500

    label = (payload.get("selection") or {}).get("label") or "audit"
    safe_name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in plaza.plaza_name)
    filename = f"audit-exceptions-{safe_name}-{label}.xlsx".replace(" ", "-")
    return send_file(
        BytesIO(content),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


@plazas_bp.get("/<plaza_identifier>/audit-exceptions")
def plaza_audit_exceptions(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    year_raw = (request.args.get("year") or "").strip()
    month_raw = (request.args.get("month") or "").strip()
    metrics_source = (request.args.get("metrics_source") or "manual").strip().lower()
    if metrics_source not in {"manual", "pipeline"}:
        metrics_source = "manual"
    try:
        year = int(year_raw) if year_raw else None
        month = int(month_raw) if month_raw else None
    except ValueError:
        log_fail("audit exceptions: invalid year/month")
        return jsonify({"error": "year and month must be integers"}), 400
    try:
        payload = build_plaza_audit_exceptions(
            plaza.plaza_identifier,
            year=year,
            month=month,
            metrics_source=metrics_source,
        )
    except ValueError as exc:
        log_fail(f"audit exceptions failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        log_fail(f"audit exceptions failed: {exc}")
        return jsonify({"error": str(exc)}), 500

    payload["plaza"] = {
        "plaza_identifier": plaza.plaza_identifier,
        "plaza_name": plaza.plaza_name,
        "plaza_code": plaza.plaza_code,
    }
    log_ok(
        f"audit exceptions for {plaza.plaza_name} "
        f"({payload['selection']['label']})"
    )
    return jsonify(payload)


@plazas_bp.get("/<plaza_identifier>/calendar-events")
def plaza_calendar_events(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    start_raw = (request.args.get("start") or "").strip()
    end_raw = (request.args.get("end") or "").strip()
    type_raw = (request.args.get("event_type") or "").strip()
    try:
        start = _parse_date(start_raw) if start_raw else None
        end = _parse_date(end_raw) if end_raw else None
        event_types = [t.strip() for t in type_raw.split(",") if t.strip()] or None
        events = list_events(
            plaza.plaza_identifier,
            start=start,
            end=end,
            event_types=event_types,
        )
    except ValueError as exc:
        log_fail(f"calendar events list failed: {exc}")
        return jsonify({"error": str(exc)}), 400

    log_ok(f"listed {len(events)} calendar events for {plaza.plaza_name}")
    return jsonify(
        {
            "plaza": {
                "plaza_identifier": plaza.plaza_identifier,
                "plaza_name": plaza.plaza_name,
            },
            "events": [e.to_dict() for e in events],
        }
    )


@plazas_bp.post("/<plaza_identifier>/calendar-events")
def create_plaza_calendar_event(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        event = create_event(plaza.plaza_identifier, data)
    except ValueError as exc:
        log_fail(f"calendar event create failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"calendar event create failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    log_ok(f"calendar event created for {plaza.plaza_name}: {event.label}")
    return jsonify(event.to_dict()), 201


@plazas_bp.patch("/<plaza_identifier>/calendar-events/<int:event_id>")
def update_plaza_calendar_event(plaza_identifier: str, event_id: int):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    event = PlazaCalendarEvent.query.filter_by(
        id=event_id,
        plaza_identifier=plaza.plaza_identifier,
    ).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        updated = update_event(event, data)
    except ValueError as exc:
        log_fail(f"calendar event update failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"calendar event update failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    log_ok(f"calendar event updated for {plaza.plaza_name}: {updated.label}")
    return jsonify(updated.to_dict())


@plazas_bp.delete("/<plaza_identifier>/calendar-events/<int:event_id>")
def delete_plaza_calendar_event(plaza_identifier: str, event_id: int):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    event = PlazaCalendarEvent.query.filter_by(
        id=event_id,
        plaza_identifier=plaza.plaza_identifier,
    ).first_or_404()
    label = event.label
    try:
        delete_event(event)
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"calendar event delete failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    log_ok(f"calendar event deleted for {plaza.plaza_name}: {label}")
    return jsonify({"ok": True})


@plazas_bp.post("/<plaza_identifier>/calendar-events/upload")
def upload_plaza_calendar_events(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    file_storage = request.files.get("file")
    try:
        rows, parse_errors = parse_upload(file_storage)
        result = bulk_upsert_from_upload(plaza.plaza_identifier, rows)
    except ValueError as exc:
        log_fail(f"calendar upload failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"calendar upload failed: {exc}")
        return jsonify({"error": str(exc)}), 400

    log_ok(
        f"calendar upload for {plaza.plaza_name}: "
        f"created={result['created']} skipped={result['skipped']} "
        f"errors={len(parse_errors)}"
    )
    return jsonify(
        {
            "created": result["created"],
            "skipped": result["skipped"],
            "errors": parse_errors,
            "parsed": len(rows),
        }
    )


@plazas_bp.post("")
def create_plaza():
    data = request.get_json(silent=True) or {}
    plaza = Plaza()
    try:
        _apply_plaza_fields(plaza, data)
        db.session.add(plaza)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        log_fail(f"plaza create failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"plaza create failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    log_ok(f"{plaza.plaza_name} created successfully")
    return jsonify(plaza.to_dict()), 201


@plazas_bp.put("/<plaza_identifier>")
def update_plaza(plaza_identifier: str):
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    data = request.get_json(silent=True) or {}
    try:
        _apply_plaza_fields(plaza, data)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        log_fail(f"plaza update failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"plaza update failed: {exc}")
        return jsonify({"error": str(exc)}), 400
    log_ok(f"{plaza.plaza_name} updated successfully")
    return jsonify(plaza.to_dict())


@plazas_bp.delete("/<plaza_identifier>")
def delete_plaza(plaza_identifier: str):
    """Delete a plaza and its plaza-scoped data, uploaded objects, and job workspaces."""
    plaza = Plaza.query.filter_by(plaza_identifier=plaza_identifier).first_or_404()
    active_statuses = ("queued", "running")
    active_job = ExceptionJob.query.filter(
        ExceptionJob.plaza_identifier == plaza_identifier,
        ExceptionJob.status.in_(active_statuses),
    ).first()
    active_batch = ExceptionPipelineBatch.query.filter(
        ExceptionPipelineBatch.plaza_identifier == plaza_identifier,
        ExceptionPipelineBatch.status.in_(active_statuses),
    ).first()
    if active_job or active_batch:
        return jsonify({"error": "Stop or wait for this plaza's active jobs before deleting it."}), 409

    # Collect related objects and local workspaces before removing their rows.
    object_keys: set[str] = set()
    tables = list(db.metadata.sorted_tables)
    for table in tables:
        if "plaza_identifier" in table.c and "s3_key" in table.c:
            object_keys.update(
                str(key)
                for key in db.session.execute(
                    db.select(table.c.s3_key).where(
                        table.c.plaza_identifier == plaza_identifier
                    )
                ).scalars()
                if key
            )

    jobs = ExceptionJob.query.filter_by(plaza_identifier=plaza_identifier).all()
    job_ids = [job.id for job in jobs]
    workspace_paths = []
    try:
        from app.services.exception_job_cleanup import _local_job_workspace

        workspace_paths = [
            path for path in (_local_job_workspace(job) for job in jobs) if path
        ]
    except Exception as exc:  # noqa: BLE001
        log_fail(f"plaza delete workspace discovery failed: {exc}")
    if job_ids:
        object_keys.update(
            str(key)
            for key in db.session.execute(
                db.select(ExceptionJobFile.s3_key).where(
                    ExceptionJobFile.job_id.in_(job_ids)
                )
            ).scalars()
            if key
        )

    # Delete every mapped table that directly records this identifier, which
    # includes the analytical distribution tables without FK constraints.
    try:
        for table in reversed(tables):
            if table.name == Plaza.__tablename__ or "plaza_identifier" not in table.c:
                continue
            db.session.execute(
                table.delete().where(table.c.plaza_identifier == plaza_identifier)
            )
        db.session.delete(plaza)
        db.session.commit()
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log_fail(f"plaza delete database operation failed for {plaza_identifier}: {exc}")
        return jsonify({"error": "Could not delete plaza data. No changes were committed."}), 500

    cleanup_warnings = []
    try:
        from app.services.exception_job_s3 import delete_keys

        delete_keys(sorted(object_keys))
    except Exception as exc:  # noqa: BLE001
        cleanup_warnings.append("Some stored files could not be removed.")
        log_fail(f"plaza delete object cleanup failed for {plaza_identifier}: {exc}")
    import shutil

    for path in workspace_paths:
        try:
            if path.is_dir():
                shutil.rmtree(path)
        except OSError as exc:
            cleanup_warnings.append("Some local job files could not be removed.")
            log_fail(f"plaza delete local workspace cleanup failed at {path}: {exc}")

    try:
        from app.services.analytics_db import delete_plaza_analytics

        analytics_rows = delete_plaza_analytics(plaza_identifier)
        log_ok(f"deleted {analytics_rows} external analytics row(s) for {plaza_identifier}")
    except Exception as exc:  # noqa: BLE001
        cleanup_warnings.append("Analytics database rows may still remain.")
        log_fail(f"plaza delete analytics cleanup failed for {plaza_identifier}: {exc}")

    # Remove UUID-keyed exception-program config entries as well as DB records.
    try:
        from app.services.repo_paths import exception_programs_root
        from app.services.exception_program_catalog import exempt_portal_root

        def save_json(path: Path, payload: dict) -> None:
            if not path.is_file():
                return
            fd, temp_name = tempfile.mkstemp(prefix=f"{path.stem}_", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                os.replace(temp_name, path)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)

        entity_map_path = exception_programs_root() / "common" / "plaza_entity_map.json"
        if entity_map_path.is_file():
            entity_map = json.loads(entity_map_path.read_text(encoding="utf-8"))
            (entity_map.get("plaza_identifier_to_entity_name") or {}).pop(
                plaza_identifier, None
            )
            save_json(entity_map_path, entity_map)

        annexure_path = (
            exempt_portal_root()
            / "Scripts" / "Excempy_Query" / "Final_7_scripts"
            / "annexure_plaza_config.json"
        )
        if annexure_path.is_file():
            annexure = json.loads(annexure_path.read_text(encoding="utf-8"))
            identifiers = annexure.get("plaza_identifiers") or {}
            matching_keys = [
                key for key, value in identifiers.items()
                if str(value or "").strip() == plaza_identifier
            ]
            configured_files = []
            for key in matching_keys:
                identifiers.pop(key, None)
                rates_files = annexure.get("rates_files") or {}
                approved_files = annexure.get("approved_exemption_files") or {}
                configured_files.extend(
                    [
                        (key, "RatesAfter April", rates_files.pop(key, None)),
                        (key, "Approved Exmption", approved_files.pop(key, None)),
                    ]
                )
            save_json(annexure_path, annexure)
            for key, folder, filename in configured_files:
                if not filename:
                    continue
                remaining = annexure.get(
                    "rates_files" if folder == "RatesAfter April" else "approved_exemption_files"
                ) or {}
                if filename in remaining.values():
                    continue
                candidate = (annexure_path.parent.parent / folder / Path(filename).name).resolve()
                safe_root = (annexure_path.parent.parent / folder).resolve()
                if safe_root == candidate.parent and candidate.is_file():
                    candidate.unlink()
    except Exception as exc:  # noqa: BLE001
        cleanup_warnings.append("Some plaza-specific program configuration could not be removed.")
        log_fail(f"plaza delete config cleanup failed for {plaza_identifier}: {exc}")

    log_ok(f"deleted plaza {plaza_identifier}; removed {len(object_keys)} stored file(s)")
    return jsonify({"deleted": True, "file_count": len(object_keys), "warnings": cleanup_warnings})
