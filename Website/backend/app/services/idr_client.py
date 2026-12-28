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
_API_PREFIX = "/api/integration/v1"
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024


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
    # Accept either the host root or the API base itself in server config.
    api_base = base.rstrip("/")
    if not api_base.endswith(_API_PREFIX):
        api_base += _API_PREFIX
    return urljoin(api_base + "/", path.lstrip("/"))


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
    payload = _get_json("plazas")
    rows = payload.get("plazas") or []
    return [row for row in rows if isinstance(row, dict)]


def list_scopes() -> list[dict]:
    payload = _get_json("scopes")
    rows = payload.get("scopes") or []
    return [row for row in rows if isinstance(row, dict)]


def list_intervals(*, plaza_name: str, scope_name: str) -> list[dict]:
    payload = _get_json(
        "intervals",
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
    return _get_json("documents", params=params)


def _fresh_download_url(document_id: int) -> str:
    payload = _get_json(f"documents/{int(document_id)}/download-url")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    row = data.get("document") if isinstance(data.get("document"), dict) else data
    url = str(row.get("download_url") or row.get("url") or "").strip()
    if not url:
        raise IdrClientError("IDR did not return a download URL for this document.")
    return url


def download_document_to_file(document_id: int, destination) -> tuple[str | None, int]:
    """Stream one document from its short-lived S3 URL into a seekable file.

    The IDR API key is used only to obtain a fresh URL. The S3 request has no
    portal headers or credentials. URLs are intentionally never returned,
    persisted, or included in errors/log messages.
    """
    for url_attempt in range(2):
        download_url = _fresh_download_url(document_id)
        response: requests.Response | None = None
        retry_response = False
        for attempt in range(len(_DOWNLOAD_RETRY_DELAYS) + 1):
            try:
                # Do not pass IDR headers, cookies, or credentials to S3.
                response = requests.get(download_url, timeout=(15, 300), stream=True)
            except requests.RequestException as exc:
                raise IdrClientError(
                    f"Could not download document {document_id} from its storage URL."
                ) from exc
            if response.status_code in {401, 403} and url_attempt == 0:
                response.close()
                retry_response = True
                break
            if (
                response.status_code not in _RETRYABLE_DOWNLOAD_STATUSES
                or attempt == len(_DOWNLOAD_RETRY_DELAYS)
            ):
                break
            response.close()
            time.sleep(_DOWNLOAD_RETRY_DELAYS[attempt])

        if retry_response:
            continue
        assert response is not None
        try:
            if response.status_code >= 400:
                if response.status_code == 404:
                    raise IdrClientError("Document not found in S3 storage.", status_code=404)
                raise IdrClientError(
                    f"S3 document download failed (HTTP {response.status_code}).",
                    status_code=response.status_code,
                )
            size = 0
            for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                if chunk:
                    destination.write(chunk)
                    size += len(chunk)
            if size <= 0:
                raise IdrClientError("IDR returned an empty file.", status_code=400)
            return response.headers.get("Content-Type"), size
        finally:
            response.close()

    raise IdrClientError(
        f"Could not refresh the storage URL for document {document_id}.", status_code=403
    )
