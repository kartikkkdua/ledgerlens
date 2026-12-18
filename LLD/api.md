# API contract

All endpoints are JSON. Authentication uses either the `ll_session` cookie (HttpOnly, SameSite=Lax), set by login or signup, or the header `Authorization: Bearer <token>`, using the token returned by those calls.

Errors use the shape `{"detail": "<message>"}`:

| Code | Meaning |
|---|---|
| 401 | not signed in or session expired |
| 403 | the resource is in your firm but your role or assignment does not allow it |
| 404 | not found in your active firm (other firms' ids are indistinguishable from ids that do not exist) |
| 409 | conflict with the current state |
| 413 | batch too large |
| 422 | validation error |

A client workspace is written `{cid}`; a document is written `{did}`.

## Auth and firms

| Method & path | Body | Response | Notes |
|---|---|---|---|
| `POST /api/auth/signup` | `{email, password (≥8), name, firm_name}` | `{user_id, firm_id, token}` | Always creates a **new** firm with the caller as owner. Returns 409 if the email exists. |
| `POST /api/auth/login` | `{email, password, firm_id?}` | `{user_id, firm_id, token}` | Without `firm_id`, uses the first firm the user belongs to. |
| `POST /api/auth/logout` | — | `{ok}` | |
| `GET /api/demo/accounts` | — | `[{email, name, role, firm, can}]` | Only when `LL_DEMO_LOGIN=1`, else 404. Lists the seeded demo accounts. |
| `POST /api/auth/demo-login` | `{email}` | `{user_id, firm_id, token}` | Only when `LL_DEMO_LOGIN=1`. Accepts the fixed demo e-mails only (403 for anything else). |
| `POST /api/auth/switch-firm` | `{firm_id}` | `{firm_id, token}` | New session bound to another firm the user belongs to. |
| `GET /api/me` | — | `{user, firm{id,name,role}, firms[], clients[]}` | `clients` lists only the workspaces the caller may open. |
| `GET /api/firm/members` | — | `[{id,email,name,role,client_id,assigned_clients[]}]` | owner/admin only |
| `POST /api/firm/members` | `{email, name, role: admin\|accountant\|client, client_id?, temporary_password?}` | `{user_id, temporary_password}` | owner/admin. Client users need `client_id`. The temporary password is returned once. |
| `GET /api/clients` | — | `[{id, name, documents{status: count}}]` | accessible workspaces only |
| `POST /api/clients` | `{name}` | `{id, name}` | owner/admin |
| `POST /api/clients/{cid}/assignments` | `{user_id}` | `{ok}` | owner/admin; accountants only |
| `DELETE /api/clients/{cid}/assignments/{user_id}` | — | `{ok}` | owner/admin |

## Documents

### `POST /api/clients/{cid}/documents` → `202`

Multipart form fields:

* `files`: repeated, up to 50 per batch.
* `simulate`: optional and demo only. One of `transient_once:extract`, `transient_once:index`, `partial_once:index`.

The response returns at once; nothing has been extracted yet:

```json
{"batch_id": "batch_…",
 "results": [
   {"filename": "a.pdf", "document_id": "doc_…", "job_id": "job_…", "status": "queued", "duplicate": false, "sha256": "…"},
   {"filename": "copy.pdf", "document_id": "doc_<existing>", "status": "ready", "duplicate": true, "sha256": "…"},
   {"filename": "notes.txt", "rejected": true, "code": "unsupported_type", "message": "Only PDF, PNG and JPEG files are accepted."}
 ]}
```

Rejection codes:

| Code | Meaning |
|---|---|
| `empty_file` | the file has no bytes |
| `file_too_large` | over 20 MB |
| `unsupported_type` | not PDF, PNG or JPEG (decided from the bytes) |
| `client_document_limit` | the workspace already has 50 documents |

A damaged file that looks like a PDF is accepted here and fails later during extraction, so the failure is recorded against a document id.

### Status and inspection

| Method & path | Response |
|---|---|
| `GET /api/clients/{cid}/documents` | `[Document]`, newest first |
| `GET /api/documents/{did}` | `Document + {jobs[], events[]}` |
| `GET /api/documents/{did}/extraction` | the extraction JSON (below); 409 if not extracted yet |
| `GET /api/documents/{did}/pages/{n}/image` | PNG of the upright page (rotated pages are rotated the same way as for OCR) |
| `GET /api/documents/{did}/file` | the original bytes |
| `POST /api/documents/{did}/retry` | `{status: "queued"}`. 409 if the document is not failed, or the failure is not retryable. |
| `DELETE /api/documents/{did}` | `{deleted}`. Bumps the client's index generation. |
| `GET /api/clients/{cid}/export` | `{client, documents: [{document, doc_type, fields, parties, invoice, warnings}]}` for ready documents |

A `Document` has these fields:

```json
{"id": "doc_…", "client_id": "cl_…", "filename": "…", "mime": "application/pdf", "size": 49995, "sha256": "…",
 "status": "queued | processing | ready | failed",
 "stage": "extract | index",          // stage running now, or the stage that failed
 "progress": "page 3/24" | null,
 "error_stage": "extract | index" | null, "error_code": "unreadable_file | ocr_unavailable | transient_error | processing_error" | null,
 "error_message": "…" | null, "retryable": 0 | 1 | null,
 "page_count": 2, "doc_type": "invoice | credit_note | registration | register | agreement | notice | receipt_log | other",
 "title": "…", "batch_id": "…", "created_at": 1797.., "updated_at": 1797.., "ready_at": 1797.. | null}
```

`events` has the shape `[{stage, event, detail, at}]`. The possible events are `queued`, `running`, `done`, `retry_scheduled`, `failed`, `requeued`, `manual_retry`, `duplicate_upload` and `ready`.

### Extraction JSON (export contract)

```jsonc
{
  "document_id": "doc_…", "filename": "…", "sha256": "…", "status": "ready", "extractor_version": "layout-v1+tesseract",
  "doc_type": "invoice", "title": "TAX INVOICE / DELIVERY CHALLAN", "page_count": 2,
  "pages": [{
    "page": 1, "width": 595.28, "height": 841.89,            // page units (PDF points)
    "method": "text_layer | ocr | text_layer+ocr", "rotation": 0, "mean_confidence": 100.0,
    "lines": [{"id": "p1-l12", "text": "Legal name: Northforge Steelworks", "bbox": [0.08, 0.24, 0.42, 0.26],
               "kind": "text | heading | table_header | table_row | summary | handwritten | footer",
               "section": "SUPPLIER / BILLED FROM", "column": "full | left | right",
               "confidence": 100.0, "handwritten": false, "flagged": false, "flag_reason": ""}]
  }],
  "fields": [{"name": "invoice_number", "value": "NST-441", "raw": "NST-441", "page": 1, "bbox": [..],
              "anchor": "Document no.: NST-441", "confidence": 100.0, "source": "text_layer"}],
  "parties": [{"role": "seller | buyer | consignee | manufacturer | registrant", "name": "…", "aliases": [],
               "gstin": "05DEMOX0441J1ZX" | null, "gstin_format_valid": true | false | null, "gstin_raw": null,
               "citations": {"name": {page, bbox, anchor, confidence, source}, "gstin": {…}}, "pages": [1, 2]}],
  "invoice": {
    "number": "NST-441", "date": "2026-12-02", "currency": "INR", "vendor": "Northforge Steelworks",
    "line_items": [{"index": 1, "page": 1, "sku": "NST-001", "description": "…", "hsn": "7211",
                    "quantity": 45.0, "uom": "KG", "unit_price": 94.0, "tax_rate": "18%", "amount": 4230.0,
                    "missing": [],                 // columns present on the document but unreadable / empty → value null
                    "not_on_document": [],         // columns the document does not have at all
                    "bbox": [..], "cell_bbox": {"amount": [..]}, "handwritten": false, "corroborated": ["quantity"]?}],
    "totals": {"subtotal": Entry|null, "taxes": [Entry], "charges": [Entry], "discounts": [Entry],
               "total": Entry|null, "page_subtotals": [Entry]},   // Entry = {label, value, raw, page, bbox, anchor, …}
    "reconciliation": {"rows_sum": 95260.0, "rows_counted": 30, "rows_missing_amount": 0,
                       "checks": [{"check": "total", "computed": 112406.8, "printed": 112406.8, "difference": 0.0,
                                   "status": "ok | mismatch", "explain": "…", "page": 2, "bbox": [..]}]}
  } | null,
  "tables": [{"id": "p1t1", "page": 1, "header": ["SKU", "Description of goods", …], "roles": ["sku", "description", …],
              "rows": [{"cells": ["NST-001", "Mild-steel flats …", …], "cell_conf": [..], "cell_bbox": [..],
                        "bbox": [..], "page": 1, "handwritten": false}]}],
  "warnings": [{"code": "total_mismatch | low_confidence_text | illegible_region | handwritten_note | handwritten_table |
                         ocr_value_normalised | ocr_value_from_repeat | unreadable_value | row_arithmetic_mismatch |
                         low_confidence_number | ocr_corroborated | rotated_input | mixed_page | field_not_found |
                         conflicting_party_value | incomplete_rows",
                "severity": "error | review | illegible | info", "page": 1 | null, "bbox": [..] | null,
                "message": "…", "text_read"?: "…", "confidence"?: 61.0}]
}
```

Value rules:

* A value that is not on the page is `null`, never `0`.
* Printed totals are reported as printed. A disagreement becomes a `total_mismatch` warning and is never corrected.
* Every bbox is `[x0, y0, x1, y1]` as fractions of the upright page.

## Questions

### `POST /api/clients/{cid}/chat`

Request body:

```json
{"question": "…", "document_id": "doc_…" | null, "session_id": "chat_…" | null, "use_cache": true}
```

* `document_id` limits the question to one document, which must belong to `{cid}`.
* `session_id` is honoured only if that chat belongs to the same user **and** the same client; otherwise a new session starts. The previous question in the same session is used for follow-ups.

Response:

```jsonc
{
  "session_id": "chat_…", "question": "…",
  "answer": {"status": "answered | not_found", "basis": "facts | passages", "text": "…"},
  "facts": {"phrases": ["steel"], "unmatched": [],
            "results": [{"subject": "steel", "kind": "bill", "document": {document_id, filename, doc_type, title},
                         "related_documents": [..],
                         "rows": [{"role": "seller (supplier / billed from) | manufacturer | GST registrant | bill-to (buyer)",
                                   "name": "…", "gstin": "…" | null, "gstin_valid": 1,
                                   "citations": [{document_id, filename, page, bbox, anchor, what, link}]}],
                         "notes": ["05DEMOX0071R1ZX on the bill belongs to the seller …"]}]} | null,
  "evidence": [{"document_id", "filename", "doc_type", "page", "section", "text", "context", "boxes", "kind",
                "score", "coverage", "matched": ["deadline", …], "also_on_pages": [], "link": "#/c/…/d/…/p/13?hl=…"}],
  "by_document": [{"document_type": "notice", "label": "service notice", "passage": Evidence | null,
                   "precedence_statements": ["…"]}],
  "conflicts": {"summary", "why_it_matters", "precedence_statements": [], "passages": [Evidence]} | null,
  "closest_miss": Evidence + {"why_not_used"} | absent,
  "query": {"terms", "carried_from_previous_question", "document_types_mentioned", "specific_terms", "document_filter"},
  "cache": {"status": "hit | miss | bypass", "key": "16 hex chars", "generation": 7, "scope": "firm+client", "age_s"?, "hits"?},
  "index_status": {"ready": 3, "queued": 0, "processing": 1, "failed": 0, "not_yet_searchable": ["new.pdf"], "note"?: "…"},
  "timing_ms": 12.4
}
```

### Other query endpoints

| Method & path | Response |
|---|---|
| `GET /api/clients/{cid}/chat/{session_id}` | `[{role, content, at}]`, same user and client only |
| `GET /api/clients/{cid}/search?q=…&document_id=…` | ranked evidence only: `[{document_id, filename, page, section, text, score, coverage, matched, boxes}]`. Not cached. |

## Operations

| Method & path | Response |
|---|---|
| `GET /api/ops/metrics` | owner/admin: `{backlog[{stage,status,count,oldest_age_s}], job_latency_last_hour{extract,index}, queries_last_hour{n,cache_hits,p50_ms,p95_ms}, failed_documents[]}` for the caller's firm |
| `GET /healthz` | `{ok: true}` |

## Citation links

A citation link has this form:

```
#/c/{client_id}/d/{document_id}/p/{page}?hl=x0,y0,x1,y1
```

It is a UI route. Opening it loads `/api/documents/{did}` and the page image through the same access check, so a link shared to an unassigned member gives 403 and a link shared to another firm gives 404.
