"""Proxy IDR Portal integration APIs for File Upload (API key stays on server)."""

from __future__ import annotations

from flask import Blueprint, jsonify, request

from app.services.auth_tokens import deny_viewer_writes, get_current_user
from app.services.idr_client import (
    IdrClientError,
    idr_configured,
    list_documents,
    list_intervals,
    list_plazas,
    list_scopes,
)
from app.services.idr_import import import_idr_documents, import_idr_documents_to_job
from app.utils.api_log import log_fail, log_ok

idr_integration_bp = Blueprint("idr_integration", __name__)


@idr_integration_bp.before_request
def _require_auth():
    if not get_current_user():
        log_fail("idr: auth required")
        return {"error": "Authentication required"}, 401
    denied = deny_viewer_writes()
    if denied:
        log_fail("idr: viewer write blocked")
        return denied
    return None


def _client_error(exc: IdrClientError):
    status = exc.status_code or 400
    if status < 400:
        status = 400
    if status > 599:
        status = 500
    return jsonify({"error": str(exc)}), status


@idr_integration_bp.get("/status")
def idr_status():
    configured = idr_configured()
    return jsonify({"configured": configured})


@idr_integration_bp.get("/plazas")
def idr_plazas():
    try:
        plazas = list_plazas()
    except IdrClientError as exc:
        return _client_error(exc)
    log_ok(f"idr plazas {len(plazas)}")
    return jsonify({"plazas": plazas})


@idr_integration_bp.get("/scopes")
def idr_scopes():
    try:
        scopes = list_scopes()
    except IdrClientError as exc:
        return _client_error(exc)
    log_ok(f"idr scopes {len(scopes)}")
    return jsonify({"scopes": scopes})


@idr_integration_bp.get("/intervals")
def idr_intervals():
    plaza_name = str(request.args.get("plaza_name") or "").strip()
    scope_name = str(request.args.get("scope_name") or "").strip()
    if not plaza_name or not scope_name:
        return jsonify({"error": "plaza_name and scope_name are required"}), 400
    try:
        intervals = list_intervals(plaza_name=plaza_name, scope_name=scope_name)
    except IdrClientError as exc:
        return _client_error(exc)
    log_ok(f"idr intervals {plaza_name}/{scope_name} count={len(intervals)}")
    return jsonify({"intervals": intervals})


@idr_integration_bp.get("/documents")
def idr_documents():
    plaza_name = str(request.args.get("plaza_name") or "").strip()
    scope_name = str(request.args.get("scope_name") or "").strip()
    year = str(request.args.get("year") or "").strip()
    month = str(request.args.get("month") or "").strip()
    req_id = str(request.args.get("req_id") or "").strip() or None
    if not plaza_name or not scope_name or not year or not month:
        return (
            jsonify({"error": "plaza_name, scope_name, year, and month are required"}),
            400,
        )
    try:
        month_i = int(month)
        year_i = int(year)
    except ValueError:
        return jsonify({"error": "year and month must be integers"}), 400
    try:
        payload = list_documents(
            plaza_name=plaza_name,
            scope_name=scope_name,
            year=year_i,
            month=month_i,
            req_id=req_id,
        )
    except IdrClientError as exc:
        return _client_error(exc)
    documents = []
    for raw_document in payload.get("documents") or []:
        if not isinstance(raw_document, dict):
            continue
        # Signed S3 URLs are short-lived bearer links. Keep them server-side;
        # imports request a fresh URL immediately before transferring a file.
        document = dict(raw_document)
        document.pop("download_url", None)
        document.pop("download_path", None)
        documents.append(document)
    log_ok(
        f"idr documents {plaza_name}/{scope_name}/{year_i}-{month_i:02d} "
        f"count={len(documents)}"
    )
    return jsonify(
        {
            "plaza_name": payload.get("plaza_name") or plaza_name,
            "scope_name": payload.get("scope_name") or scope_name,
            "year": payload.get("year") or f"{year_i:04d}",
            "month": payload.get("month") or f"{month_i:02d}",
            "documents": documents,
        }
    )


@idr_integration_bp.post("/import")
def idr_import():
    body = request.get_json(silent=True) or {}
    job_uuid = str(body.get("job_uuid") or "").strip()
    if job_uuid:
        items = body.get("items") or []
        if not isinstance(items, list):
            return jsonify({"error": "items must be a list"}), 400
        try:
            result = import_idr_documents_to_job(job_uuid=job_uuid, items=items)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except IdrClientError as exc:
            return _client_error(exc)
        log_ok(
            f"idr job import job={job_uuid} "
            f"files={len(result.get('imported') or [])} "
            f"skipped={len(result.get('skipped') or [])}"
        )
        return jsonify(result)

    plaza_identifier = str(body.get("plaza_identifier") or "").strip()
    input_set_uuid = str(body.get("input_set_uuid") or "").strip() or None
    items = body.get("items") or []
    if not isinstance(items, list):
        return jsonify({"error": "items must be a list"}), 400
    try:
        year = int(body.get("year") or 0)
        month = int(body.get("month") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "year and month must be integers"}), 400
    try:
        result = import_idr_documents(
            plaza_identifier=plaza_identifier,
            year=year,
            month=month,
            input_set_uuid=input_set_uuid,
            items=items,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except IdrClientError as exc:
        return _client_error(exc)
    log_ok(
        f"idr import plaza={plaza_identifier} {year}-{month:02d} "
        f"files={len(result.get('imported') or [])} "
        f"skipped={len(result.get('skipped') or [])}"
    )
    return jsonify(result)
