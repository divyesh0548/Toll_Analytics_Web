# IDR Portal → External Processing Site Integration Guide

Use this document to build a second website that **fetches documents directly from IDR Portal** (no manual download/re-upload).

Both sites belong to the same organization. Integration uses **live plaza and scope lists from IDR**, not hardcoded defaults.

---

## Status

**Integration document-fetch APIs are implemented on IDR Portal.**

| Item | Detail |
|---|---|
| Base path | `/api/integration/v1` |
| Route file | `backend/routes/integration.js` |
| Auth middleware | `backend/middleware/integrationApiKey.js` |
| Mounted in | `backend/index.js` |
| Existing portal APIs | **Not modified** (kept separate) |
| Auth | API key via `INTEGRATION_API_KEY` env var |

---

## 1. Goal / UX on the processing website

User flow:

1. Select **Plaza** (from IDR live list)
2. Select **Scope** (from IDR live list)
3. Select **Interval / month** (from IDR intervals for that plaza+scope)
4. See available uploaded documents
5. Attach / fetch selected document(s) into processing workflow

IDR remains the source of truth for plazas, scopes, intervals, metadata, and file bytes.

---

## 2. Authentication (required)

All `/api/integration/v1/*` endpoints require an API key.

### Header (preferred)

```http
X-API-Key: <INTEGRATION_API_KEY>
```

### Alternate header

```http
Authorization: ApiKey <INTEGRATION_API_KEY>
```

### IDR env var

```env
INTEGRATION_API_KEY=<shared-secret>
```

If the key is missing on the server, endpoints return `503 Integration API is not configured`.  
If the key is wrong/missing on the request, endpoints return `401`.

**Do not hardcode the key in frontend source for a public browser app.** Prefer calling these APIs from the processing site **backend**.

---

## 3. Implemented APIs

Base URL example:

```text
https://idr.snttechverse.com/api/integration/v1
```

Local example:

```text
http://localhost:3000/api/integration/v1
```

### 3.1 Get plazas (live list)

`GET /api/integration/v1/plazas`

Response `200`:

```json
{
  "success": true,
  "plazas": [
    { "id": 1, "plaza_name": "Aroli" },
    { "id": 2, "plaza_name": "Bhojpuri" }
  ]
}
```

---

### 3.2 Get scopes (live list)

`GET /api/integration/v1/scopes`

Response `200`:

```json
{
  "success": true,
  "scopes": [
    {
      "id": 10,
      "scope_name": "Revenue (Operations)",
      "documents": [
        {
          "document_name": "Concessionaire/Project Vehicles List",
          "extension": "xlsx",
          "sort_order": 0
        }
      ]
    }
  ]
}
```

---

### 3.3 Get intervals for plaza + scope

`GET /api/integration/v1/intervals?plaza_name=Aroli&scope_name=Revenue%20(Operations)`

Required query:
- `plaza_name`
- `scope_name`

Response `200`:

```json
{
  "success": true,
  "intervals": [
    {
      "req_id": "LL3HTC7Y00",
      "plaza_name": "Aroli",
      "scope_name": "Revenue (Operations)",
      "from_date": "2025-12-31T00:00:00.000Z",
      "to_date": "2026-04-29T00:00:00.000Z",
      "due_date": "2026-05-19T00:00:00.000Z",
      "done": false,
      "months": [
        {
          "year": "2026",
          "month": "01",
          "label": "January 2026",
          "uploaded_count": 4
        }
      ]
    }
  ]
}
```

Notes:
- Use exact `plaza_name` / `scope_name` values returned by list APIs.
- `month` is always two digits (`01`–`12`).
- `uploaded_count` = number of uploaded files for that month (not N/A empty slots).

---

### 3.4 List documents for plaza + scope + month

`GET /api/integration/v1/documents?plaza_name=Aroli&scope_name=Revenue%20(Operations)&year=2026&month=01`

Required query:
- `plaza_name`
- `scope_name`
- `year` (`YYYY`)
- `month` (`1`–`12` or `01`–`12`)

Optional query:
- `req_id` — limit to one IDR request row
- `document_type` — exact document type name
- `include_rejected=true` — include rejected uploads (default excludes rejected)

Response `200`:

```json
{
  "success": true,
  "plaza_name": "Aroli",
  "scope_name": "Revenue (Operations)",
  "year": "2026",
  "month": "01",
  "documents": [
    {
      "id": 12345,
      "req_id": "LL3HTC7Y00",
      "document_type": "Vehicle Transaction Report from TMS (VRN/TTR Report)",
      "file_name": "01. Daily MIS Traffic _ Revenue Aroli Plaza_JAN-2026.xls",
      "extension": "xls",
      "modified_time": "2026-02-10T11:22:33.000Z",
      "is_rejected": false,
      "is_not_applicable": false,
      "reason": null,
      "download_path": "/api/integration/v1/documents/12345/download"
    }
  ]
}
```

Default filters:
- only rows with an uploaded file
- excludes `is_not_applicable`
- excludes rejected unless `include_rejected=true`

---

### 3.5 Download one document (bytes)

`GET /api/integration/v1/documents/:document_id/download`

Example:

```http
GET /api/integration/v1/documents/12345/download
X-API-Key: <INTEGRATION_API_KEY>
```

Response:
- Binary file stream
- `Content-Type` from storage (or `application/octet-stream`)
- `Content-Disposition: attachment; filename="<file>"`

Use this for attaching a selected document into the processing site.

---

### 3.6 Download month package as ZIP

`GET /api/integration/v1/documents/zip?plaza_name=Aroli&scope_name=Revenue%20(Operations)&year=2026&month=01`

Required query:
- `plaza_name`, `scope_name`, `year`, `month`

Optional query:
- `req_id`
- `document_type`

Response:
- `application/zip` stream
- ZIP entries grouped by document type folder

Returns `404` if no uploaded documents match.

---

## 4. Suggested UI mapping on processing website

| UI control | API |
|---|---|
| Plaza dropdown | `GET /plazas` |
| Scope dropdown | `GET /scopes` |
| Interval / month picker | `GET /intervals?plaza_name=&scope_name=` |
| Document checklist | `GET /documents?plaza_name=&scope_name=&year=&month=` |
| Attach one doc | `GET /documents/:id/download` |
| Attach whole month | `GET /documents/zip?...` |

Do **not** hardcode plaza/scope names.

---

## 5. Minimal happy-path sequence

```text
1) GET /api/integration/v1/plazas
2) GET /api/integration/v1/scopes
3) User selects plaza + scope
4) GET /api/integration/v1/intervals?plaza_name=...&scope_name=...
5) User selects year + month (and optional req_id)
6) GET /api/integration/v1/documents?plaza_name=...&scope_name=...&year=...&month=...
7) User selects document ids
8) GET /api/integration/v1/documents/{id}/download
9) Processing site attaches file(s) to its workflow
```

Example curl:

```bash
curl -H "X-API-Key: $INTEGRATION_API_KEY" \
  "https://idr.snttechverse.com/api/integration/v1/plazas"

curl -H "X-API-Key: $INTEGRATION_API_KEY" \
  "https://idr.snttechverse.com/api/integration/v1/documents?plaza_name=Aroli&scope_name=Revenue%20(Operations)&year=2026&month=01" \
  -o documents.json

curl -H "X-API-Key: $INTEGRATION_API_KEY" \
  "https://idr.snttechverse.com/api/integration/v1/documents/12345/download" \
  -o file.bin
```

---

## 6. File system map (S3)

Bucket: value of `AWS_S3_BUCKET_NAME` (currently `snt-idr`)  
Region: `AWS_REGION`

Object key pattern:

```text
IDR/{plaza_name}/{scope_name}/{document_type}/{MM}-{YYYY}/{sanitized_filename}
```

Example:

```text
IDR/Aroli/Revenue (Operations)/Vehicle Transaction Report from TMS (VRN/TTR Report)/01-2026/report.xls
```

Notes:
- External apps should **not** scrape S3 directly unless separately granted IAM access.
- Prefer IDR integration download endpoints (they proxy from S3 securely).
- `document_type` may contain spaces/parentheses/`/`.

---

## 7. Database map (how plaza/month resolves to files)

1. `plaza` → master plaza names  
2. `scope` + `scope_documents` → master scopes and required document types  
3. `idr_master` → request header (`req_id`, plaza, scope, from/to/due)  
4. `document_master` → month slots and uploaded file URLs (`year`, `month`, `document_url`, `document_type`)

Join path used by integration APIs:

```text
plaza/scope selection
  -> idr_master (req_id + interval)
  -> document_master (year/month uploads)
  -> S3 object via document_url
```

---

## 8. Error responses

Common JSON errors:

```json
{ "success": false, "message": "..." }
```

| Status | Meaning |
|---|---|
| 400 | Missing/invalid query params |
| 401 | Missing/invalid API key |
| 404 | No matching documents / document not found |
| 503 | `INTEGRATION_API_KEY` not configured on IDR |
| 500 | Unexpected server/storage error |

---

## 9. Implementation notes for the other agent

1. Store IDR base URL + API key in processing-site env.
2. Call APIs from backend (recommended).
3. Always load plaza/scope lists dynamically.
4. Prefer values returned by IDR (exact spelling/casing).
5. Normalize month to two digits when calling document APIs.
6. Use `download_path` from list response, or build `/api/integration/v1/documents/{id}/download`.
7. Handle empty months (`uploaded_count = 0`) gracefully.
8. Do not depend on portal UI session cookies.

---

## 10. Out of scope (not provided by these APIs)

- Creating IDR requests
- Uploading/replacing documents back into IDR
- Reject / mark done / reminders
- Unauthenticated public file access

---

## 11. Existing portal APIs (reference only — do not use for integration)

These remain for the IDR website UI and were **not changed**:

- `GET /api/users/plazas-list` (session auth)
- `GET /api/scope` (session auth)
- `GET /api/idr/documents/:req_id` (session auth)
- `GET /api/idr/download-document` (session auth)
- `GET /api/idr/public/documents/:req_id` (public metadata only; no file bytes)

For the processing website, use **only** `/api/integration/v1/*`.
