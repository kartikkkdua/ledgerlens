# Data model

The schema lives in `practice_desk/db.py` and is created at start-up. The prototype uses SQLite in WAL mode. Every tenant table carries `firm_id` and `client_id` (denormalised on purpose), so each query can filter on both without a join.

```mermaid
erDiagram
  firms ||--o{ memberships : has
  users ||--o{ memberships : has
  firms ||--o{ clients : owns
  clients ||--o{ assignments : "accountants assigned"
  users ||--o{ assignments : ""
  users ||--o{ sessions : ""
  clients ||--o{ documents : contains
  documents ||--o{ jobs : "extract, index"
  documents ||--o{ job_events : history
  documents ||--|| extractions : "JSON result"
  documents ||--o{ parties : "seller, buyer, manufacturer, registrant"
  documents ||--o{ line_items : ""
  documents ||--o{ chunks : "search units"
  chunks ||--|| chunks_fts : "FTS5 (porter)"
  clients ||--o{ chat_sessions : ""
  chat_sessions ||--o{ chat_messages : ""
  clients ||--o{ query_cache : "answers"
```

| Table | Key | Important columns | Notes |
|---|---|---|---|
| `firms` | `id` | `name` | tenant |
| `users` | `id`, unique `email` | `password_hash` (scrypt, n=2^14) | a user may belong to several firms |
| `memberships` | `(firm_id, user_id)` | `role` ∈ owner/admin/accountant/client, `client_id` (client users only) | |
| `clients` | `id` | `firm_id`, `name`, `index_generation` | the generation goes up when a document becomes ready or is deleted |
| `assignments` | `(client_id, user_id)` | | accountant ↔ client |
| `sessions` | `token_hash` (sha256 of the token) | `user_id`, `firm_id`, `expires_at` | the raw token is never stored |
| `documents` | `id`, **unique `(client_id, sha256)`** | `status`, `stage`, `progress`, `error_stage`, `error_code`, `retryable`, `doc_type` | the unique key is the deduplication rule |
| `jobs` | `id`, **unique `(document_id, stage)`** | `status` ∈ queued/running/done/failed, `attempts`, `max_attempts`, `next_run_at`, `locked_by`, `locked_at`, `fault` | a retry reuses the row, never adds one |
| `job_events` | autoincrement | `stage`, `event`, `detail`, `at` | the status timeline shown in the UI |
| `extractions` | `document_id` | `result_json`, `extractor_version` | the export contract |
| `parties` | autoincrement | `role`, `name`, `aliases_json`, `gstin`, `gstin_valid`, `citations_json` | answers supplier, manufacturer and GSTIN questions |
| `line_items` | autoincrement | `description`, `quantity`, `unit_price`, `amount` (NULL when absent) | product matching for fact questions |
| `chunks` | autoincrement | `page`, `kind` (sentence/line/row/note/heading), `section`, `text`, `context`, `boxes_json` | search units |
| `chunks_fts` | rowid = `chunks.id` | `text`, `section` | external-content FTS5. Triggers keep it in sync on insert and delete, including cascades |
| `chat_sessions` | `id` | `user_id`, `firm_id`, `client_id` | one conversation belongs to one user in one client |
| `chat_messages` | autoincrement | `role`, `content_json` | |
| `query_cache` | `key` | `firm_id`, `client_id`, `generation`, `created_at`, `hits`, `response_json` | |
| `query_log` | autoincrement | `cache` (hit/miss/bypass), `ms` | latency and hit-ratio metrics |

**Deletion.** Deleting a document cascades to its jobs, events, extraction, parties, line items and chunks; the FTS rows go through a trigger. It also bumps `clients.index_generation` and removes the files.

**Production mapping.**
* Same tables in Postgres, with row-level security policies on `firm_id = current_setting('app.firm_id')`.
* `chunks_fts` becomes a `tsvector` column with a GIN index, partitioned by `firm_id`, or moves to OpenSearch.
* `query_cache` moves to Redis.
* Files move to object storage.
