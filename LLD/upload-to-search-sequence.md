# Upload-to-search sequence

```mermaid
sequenceDiagram
  autonumber
  actor A as Accountant (browser)
  participant API as API
  participant ACL as auth.require_client
  participant FS as File store
  participant DB as DB (documents, jobs, events)
  participant W as Worker thread
  participant X as Extractor (text layer / OCR)
  participant IX as Search index (chunks + FTS5)
  participant C as Answer cache

  A->>API: POST /api/clients/{cid}/documents (files[])
  API->>ACL: caller(session) → firm; client in firm? assigned?
  ACL-->>API: ok (else 404 / 403)
  API->>API: sniff type from bytes, size limit, sha256
  API->>DB: SELECT documents WHERE client_id, sha256
  alt same bytes already in this client
    DB-->>API: existing document
    API-->>A: 202 {document_id: existing, duplicate: true}
  else new content
    API->>FS: write original (temp file + rename)
    API->>DB: INSERT document(queued, extract) + job(extract, queued) + event
    API-->>A: 202 {document_id, status: queued}
  end

  loop every 0.5 s while idle
    W->>DB: BEGIN IMMEDIATE; claim fair job (firm served longest ago, per-firm cap)
  end
  DB-->>W: job(extract), attempts+1; document → processing
  W->>FS: read original
  W->>X: per page: text layer or OCR (bounded, timeout)
  X-->>W: words → lines/tables → fields, parties, items, checks, warnings
  W->>DB: TX: replace extraction + parties + line_items; job done; upsert index job (queued)
  W->>DB: claim job(index)
  W->>IX: TX: DELETE chunks(doc); INSERT sentence/line/row units (FTS triggers)
  W->>DB: same TX: document → ready; client.index_generation += 1; job done; event ready

  Note over A,DB: Meanwhile the UI polls GET /api/clients/{cid}/documents every 2 s:<br/>Queued → Processing · extract (page i/n) → Queued · index → Processing · index → Ready

  A->>API: POST /api/clients/{cid}/chat {question, session_id}
  API->>ACL: client access check (+ document filter must be in client)
  API->>DB: previous question of this (user, client) session
  API->>C: key(firm, client, question, filter, follow-up, generation, versions)
  alt hit
    C-->>API: cached answer (cache.status = hit)
  else miss
    API->>DB: party facts (supplier / manufacturer / GSTIN questions)
    API->>IX: FTS5 MATCH … AND firm_id AND client_id AND status = 'ready'
    IX-->>API: ranked units with page + boxes
    API->>API: re-rank by coverage, answerability, conflicts
    API->>C: store (purge older generations, LRU cap)
  end
  API-->>A: answer + evidence + citation links + cache + index_status
  A->>API: open citation → GET /api/documents/{did}/pages/{n}/image (same checks)
```

## Failure branches

* **Extractor raises `Unreadable`.** The job and document go to `failed` with `error_stage = extract` and `retryable = 0`. Other jobs are unaffected.
* **Extractor or indexer raises a transient error.** The job is re-queued with `next_run_at` set by backoff. On attempt 3 it goes to `failed` with `retryable = 1`. Manual retry re-runs only the failed stage.
* **The process dies while running.** At the next start, `recover_stale` re-queues the job. Partial index rows are invisible, because the document is not `ready`, and are replaced by the retry.
