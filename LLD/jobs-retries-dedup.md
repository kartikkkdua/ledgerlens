# Jobs, retries and deduplication

## Document status vs job status

The document's `status` is what users see. The job rows are the work items.

| Document status | Meaning | Searchable? |
|---|---|---|
| `queued` | waiting for a worker. `stage` says which stage is next (`extract` or `index`) | no |
| `processing` | a worker is running `stage`. `progress` shows `page i/n` during extraction | no |
| `ready` | extraction stored and search units committed | **yes** |
| `failed` | `error_stage` says whether extraction or indexing failed. `error_code` and `error_message` explain. `retryable` is 0 or 1 | no |

The stages run in order: `extract` (file → extraction JSON, parties, line items), then `index` (extraction → search units, document `ready`, client `index_generation + 1`).

## Job states

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running: claim (attempts + 1, locked_by, locked_at)
  running --> done: stage output committed
  running --> queued: transient error and attempts < max_attempts<br/>next_run_at = now + base · 2^(attempts-1)
  running --> failed: permanent error (unreadable file)<br/>or attempts == max_attempts
  running --> queued: lease expired / restart (recover_stale)
  failed --> queued: POST /documents/{id}/retry (retryable only; attempts reset)
```

| Rule | Value |
|---|---|
| `max_attempts` | 3 (`PD_MAX_ATTEMPTS`) |
| Backoff | `PD_RETRY_BASE_S` × 2^(n-1): 2 s, then 4 s |
| Permanent errors | `Unreadable`: damaged or truncated PDF, password-protected PDF, too many pages, undecodable or oversized image. Recorded with `retryable = 0`; manual retry returns 409 |
| Transient errors | `OcrUnavailable` (Tesseract timeout or missing), `TransientError`, any unexpected exception. Retried up to the limit, then `failed` with `retryable = 1` |
| No infinite loop | a retry happens only while `attempts < max_attempts`. Manual retry is an explicit user action |

## Claiming and fairness (`worker.claim`)

Claiming runs inside one `BEGIN IMMEDIATE` transaction:

1. **Fair pick.** Take a queued job with `next_run_at <= now` whose firm has fewer than `FIRM_MAX_RUNNING` running jobs. Order by that firm's most recent `started_at` (oldest first), then by `created_at`.
2. **Work-conserving fallback.** If nothing qualifies and no more than one firm has runnable work, take the oldest runnable job anyway, so a single busy firm still uses every thread.
3. **Mark it running.** Set `status = 'running'`, `attempts + 1`, `locked_by`, `locked_at`, `started_at`, and set the document to `processing`.

OCR concurrency is capped separately, process-wide, by a semaphore (`PD_OCR_CONCURRENCY`).

## Idempotent stages: safe retries after partial writes

* **extract.** Inside one transaction: `DELETE parties, line_items WHERE document_id`, `INSERT OR REPLACE extractions`, insert the new rows, mark the job done, and upsert the `index` job (`ON CONFLICT (document_id, stage) DO UPDATE … status = 'queued', attempts = 0`).
* **index.** Inside one transaction: `DELETE chunks WHERE document_id`, insert all chunks (FTS triggers follow), set the document `ready`, bump the generation, and mark the job done.
* **A crash between commits leaves the document not ready.** Search joins on `documents.status = 'ready'`, so partial output is never served. The retry deletes and rewrites it.

The fault injection `partial_once:index` proves this. It commits half the chunks, then raises. The test asserts that the half-written document is not searchable and that after the retry the chunk count equals a clean run (`tests/test_jobs.py::test_partial_write_then_retry_does_not_duplicate`, eval check P2).

## Deduplication

| Case | Result |
|---|---|
| Same bytes uploaded again to the **same client** (any filename) | unique `(client_id, sha256)` → the existing document is returned with `duplicate: true`. No new document, job or search unit. A `duplicate_upload` event is logged |
| Same filename, **different bytes** | new sha256 → new document. Identity is the content, not the name |
| Same bytes uploaded to **another client** or another firm | separate document. Each workspace is independent |
| The same file twice in one batch | the second is answered as a duplicate of the first |
| Retry of a stage that already wrote output | delete-then-insert in one transaction, so output is never duplicated |

## Persistence: what survives a restart

* **Survives.** Everything committed: the SQLite database (users, firms, documents, jobs, events, extraction, chunks, chat, cache) and the files under `PD_DATA_DIR`.
* **On start-up.** `recover_stale(lease_s=0)` re-queues every job left `running` (its worker died with the process) and records a `requeued` event. The attempt it used still counts toward `max_attempts`.
* **In a multi-process deployment.** The same function runs periodically with `JOB_LEASE_S` (300 s), so a crashed worker's job is picked up by another.
* **Lost.** Only in-memory work in progress (a half-OCR'd page). It is redone on the retry.
* **Free hosting.** The container disk may be wiped on redeploy or sleep. The start-up then restores the demo data processed at image build time; uploads made since are lost. A persistent volume (`PD_DATA_DIR`) keeps everything.
