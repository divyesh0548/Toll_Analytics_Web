"""HTTP client for IDR Portal integration APIs (server-side only)."""

from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import urljoin

import requests


class IdrClientError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


_DOWNLOAD_RETRY_DELAYS = (1, 2)
_RETRYABLE_DOWNLOAD_STATUSES = {429, 502, 503, 504}


def idr_configured() -> bool:
    return bool(idr_base_url() and idr_api_key())


def idr_base_url() -> str:
    return (
        os.getenv("IDR_BASE_URL", "").strip()
        or os.getenv("IDR_INTEGRATION_BASE_URL", "").strip()
    ).rstrip("/")


def idr_api_key() -> str:
    return (
        os.getenv("IDR_API_KEY", "").strip()
        or os.getenv("INTEGRATION_API_KEY", "").strip()
    )


def _headers() -> dict[str, str]:
    key = idr_api_key()
    if not key:
        raise IdrClientError(
            "IDR integration is not configured. Set IDR_BASE_URL and IDR_API_KEY.",
            status_code=503,
        )
    return {"X-API-Key": key, "Accept": "application/json"}


def _url(path: str) -> str:
    base = idr_base_url()
    if not base:
        raise IdrClientError(
            "IDR integration is not configured. Set IDR_BASE_URL and IDR_API_KEY.",
            status_code=503,
        )
    return urljoin(base + "/", path.lstrip("/"))


def _get_json(path: str, params: dict[str, Any] | None = None) -> dict:
    try:
        response = requests.get(
            _url(path),
            headers=_headers(),
            params=params or {},
            timeout=60,
        )
    except requests.RequestException as exc:
        raise IdrClientError(f"Could not reach IDR Portal: {exc}") from exc

    if response.status_code == 401:
        raise IdrClientError("IDR rejected the API key.", status_code=401)
    if response.status_code == 503:
        raise IdrClientError(
            "IDR integration API is not configured on the IDR server.",
            status_code=503,
        )
    if response.status_code >= 400:
        message = _error_message(response) or f"IDR request failed ({response.status_code})"
        raise IdrClientError(message, status_code=response.status_code)

    try:
        payload = response.json()
    except ValueError as exc:
        raise IdrClientError("IDR returned a non-JSON response.") from exc
    if isinstance(payload, dict) and payload.get("success") is False:
        raise IdrClientError(
            str(payload.get("message") or "IDR request failed"),
            status_code=response.status_code,
        )
    return payload if isinstance(payload, dict) else {"success": True, "data": payload}


def _error_message(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "").strip()[:300]
    if isinstance(payload, dict):
        return str(payload.get("message") or payload.get("error") or "").strip()
    return ""


def list_plazas() -> list[dict]:
    payload = _get_json("/api/integration/v1/plazas")
    rows = payload.get("plazas") or []
    return [row for row in rows if isinstance(row, dict)]


def list_scopes() -> list[dict]:
    payload = _get_json("/api/integration/v1/scopes")
    rows = payload.get("scopes") or []
    return [row for row in rows if isinstance(row, dict)]


def list_intervals(*, plaza_name: str, scope_name: str) -> list[dict]:
    payload = _get_json(
        "/api/integration/v1/intervals",
        params={"plaza_name": plaza_name, "scope_name": scope_name},
    )
    rows = payload.get("intervals") or []
    return [row for row in rows if isinstance(row, dict)]


def list_documents(
    *,
    plaza_name: str,
    scope_name: str,
    year: int | str,
    month: int | str,
    req_id: str | None = None,
    document_type: str | None = None,
    include_rejected: bool = False,
) -> dict:
    params: dict[str, Any] = {
        "plaza_name": plaza_name,
        "scope_name": scope_name,
        "year": str(year).strip(),
        "month": f"{int(month):02d}",
    }
    if req_id:
        params["req_id"] = req_id
    if document_type:
        params["document_type"] = document_type
    if include_rejected:
        params["include_rejected"] = "true"
    return _get_json("/api/integration/v1/documents", params=params)


def download_document(document_id: int) -> tuple[bytes, str, str | None]:
    """
    Return (body, file_name, content_type).
    """
    path = f"/api/integration/v1/documents/{int(document_id)}/download"
    response: requests.Response
    for attempt in range(len(_DOWNLOAD_RETRY_DELAYS) + 1):
        try:
            response = requests.get(
                _url(path),
                headers={**_headers(), "Accept": "*/*"},
                timeout=300,
                stream=True,
            )
        except requests.RequestException as exc:
            raise IdrClientError(f"Could not download from IDR Portal: {exc}") from exc

        if (
            response.status_code not in _RETRYABLE_DOWNLOAD_STATUSES
            or attempt == len(_DOWNLOAD_RETRY_DELAYS)
        ):
            break
        response.close()
        time.sleep(_DOWNLOAD_RETRY_DELAYS[attempt])

    if response.status_code == 401:
        raise IdrClientError("IDR rejected the API key.", status_code=401)
    if response.status_code == 404:
        raise IdrClientError("Document not found on IDR.", status_code=404)
    if response.status_code >= 400:
        message = _error_message(response) or f"IDR download failed ({response.status_code})"
        raise IdrClientError(message, status_code=response.status_code)

    file_name = _filename_from_disposition(
        response.headers.get("Content-Disposition")
    ) or f"idr_document_{document_id}"
    content_type = response.headers.get("Content-Type")
    body = response.content
    if not body:
        raise IdrClientError("IDR returned an empty file.", status_code=400)
    return body, file_name, content_type


def _filename_from_disposition(header: str | None) -> str | None:
    if not header:
        return None
    # attachment; filename="report.xls"
    parts = [part.strip() for part in header.split(";")]
    for part in parts:
        lower = part.lower()
        if lower.startswith("filename*="):
            value = part.split("=", 1)[1].strip().strip('"')
            if "''" in value:
                value = value.split("''", 1)[1]
            return value or None
        if lower.startswith("filename="):
            return part.split("=", 1)[1].strip().strip('"') or None
    return None
