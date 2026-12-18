# Practice Desk: high-level design

Practice Desk lets accounting practices (firms) upload a client's paperwork, see it transcribed and structured, and ask questions answered only from that client's documents, with page-level citations.

This document covers the production design for thousands of accountants. It also says which parts of it the deployed prototype implements and how. Diagrams are in [system-diagram.md](system-diagram.md). The low-level contracts are in [../LLD](../LLD).

## 1. Tenancy boundaries

```
firm (tenant) ──< client workspace ──< document ──< page / line / table row / search unit
   │                    │
   └──< membership      └──< assignment (accountant ↔ client)
        (owner | admin | accountant | client user)
```

* A firm is the isolation unit. Every row of tenant data carries `firm_id` and `client_id`. Every query filters by both.
* The caller's firm comes from the session, never from the request. An id from another firm does not exist for the caller, so the API answers 404 and never reveals that it exists.
* Inside a firm:
  * owners and admins see every client;
  * accountants see only clients they are assigned to (403 otherwise);
  * client users are bound to one client workspace.
* Signing up always creates a new firm. Joining an existing firm takes an owner or admin.
* Chat sessions, cached answers and search are scoped to one firm and one client workspace. Switching client starts a new conversation.

## 2. Components

| Component | Responsibility | Prototype | Production |
|---|---|---|---|
| Web UI | upload, status, inspect extraction, chat, citations | static JS served by the API | same, on a CDN |
| API | auth, access checks, upload acknowledgement, chat | FastAPI process | stateless containers behind a load balancer, scaled on CPU and RPS |
| Object store | original files, rendered page images | local disk under `PD_DATA_DIR/files/{firm}/{client}/{doc}` | S3/GCS, keys prefixed by firm and client, per-firm KMS keys optional |
| Metadata DB | firms, users, memberships, documents, jobs, extraction JSON, parties, line items | SQLite (WAL) | Postgres with row-level security on `firm_id`, read replicas for the UI |
| Queue | extract and index jobs | `jobs` table claimed with `BEGIN IMMEDIATE` | SQS or Redis Streams, with one logical sub-queue per firm and a scheduler in front (see §5) |
| Extraction workers | text layer, OCR, layout, fields | threads in the API process | separate autoscaled CPU pool. OCR pods are separate from text-layer pods |
| Index workers | build search units, mark document ready | same threads | small separate pool (cheap, I/O-bound) |
| Search index | clause-level full text (BM25) | SQLite FTS5 | Postgres FTS partitioned by firm, or OpenSearch with one index alias per firm. An optional vector index sits alongside |
| Answer cache | repeated question → assembled cited answer | `query_cache` table | Redis, key prefix `firm:client:generation` |
| Metrics | backlog, latency, failures, cache hits | `/api/ops/metrics` | Prometheus/OpenTelemetry, with alerts |

The prototype is one container (API, workers and UI) so that reviewers get a single URL. Its module boundaries match the production services: `ingest.py` is the upload path, `worker.py` the job runner, `extract/` the extraction service, `search/` the query service. Splitting them changes deployment, not code structure.

## 3. Request flows

**Upload.**
1. Validate type from the bytes and check the size.
2. Compute the sha256.
3. Look up `(client_id, sha256)`. If it exists, return the existing document (`duplicate: true`).
4. Write the file, insert the document and an `extract` job, and answer `202` with the document id.

No extraction happens on the request path.

**Processing.**
1. A worker claims `extract`.
2. The worker routes each page:
   * a page with a text layer is read from that layer;
   * a page without one is rendered and OCR'd;
   * a mixed page is read from the text layer and its picture areas are OCR'd.
3. The layout pass produces lines and tables. Fields, parties and line items are extracted, and totals are reconciled.
4. The worker stores the result in one transaction and enqueues `index`.
5. The `index` job builds search units, writes them in one transaction, marks the document `ready` and bumps the client's `index_generation`.

**Question.**
1. Check access.
2. Look up the cache under `(firm, client, question, filter, follow-up context, generation, versions)`.
3. On a miss, two paths run:
   * questions about suppliers, manufacturers and GSTINs are answered from party records;
   * all other questions use FTS5 BM25 recall over ready documents, then a coverage re-rank.
4. The answer is composed only from quoted passages and extracted values, each with a citation link.
5. Store the answer in the cache.

## 4. Production-scale assumptions

| Quantity | Assumption | Derived |
|---|---|---|
| Firms | 1,500 independent firms | median 3 accountants, long tail up to 150 |
| Accountants | 5,000 registered, 30% active on a normal day, 60% in filing week | 3,000 active at peak, about 600 concurrent in the peak hour |
| Client workspaces | about 40 per accountant | 200k workspaces, each capped at 50 documents (the brief's limit) |
| Document inflow | normal day: 15 documents per active accountant. Filing week: 60 | about 22k/day normal, about 180k/day peak |
| Pages | 3.5 pages per document on average. 30% of pages need OCR | peak 630k pages/day, of which about 190k are OCR pages |
| Peak hour | 3× the hourly average | about 7,900 OCR pages/hour ≈ 2.2 OCR pages/s |
| Queries | 25 questions per active accountant per day | 75k/day peak; peak hour about 9k (2.5/s, bursts of 10/s) |
| Storage | 350 KB per original plus about 150 KB of page images | about 90 GB/day peak. Retention is 8 years, tiered to infrequent-access storage after 90 days |

**Targets (SLOs)**
* Upload acknowledged in p99 < 1 s.
* A text document is ready in p95 < 30 s and a scanned one in p95 < 3 min, measured in the peak hour.
* Question answered in p95 < 1.5 s on a cache miss and < 100 ms on a hit.

## 5. Capacity plan and what scales separately

* **OCR workers.** OCR is the only heavy step. Tesseract at about 300 dpi takes about 1.5 to 2.5 CPU-seconds per page; the prototype measured 1.5 to 4 s per page on one core, including a second recall pass. At 2.2 pages/s that is about 5 cores busy. Provision 12 to 16 cores at peak for headroom and retries, and autoscale on queue depth and oldest-job age. Pods are CPU-only; no GPU is needed.
* **Text-layer workers.** About 0.05 s per page. Two small pods cover the peak.
* **Index workers.** Milliseconds per document. One or two pods.
* **API and query.** BM25 over one client's index (at most 50 documents, a few thousand units) takes single-digit milliseconds. Two to four API pods cover 10 q/s with room to spare. The search store is sharded or partitioned by firm, so one large firm never makes another firm's index bigger.
* **Database.** Writes come from workers, about 200 documents/min at peak. Reads come from the UI and polling, served by a replica. Chat and job tables are partitioned by month.

## 6. Shared-resource limits: one busy firm cannot starve the others

* **Fair claiming** (implemented). A worker picks the next job from the firm served longest ago. A firm already running `FIRM_MAX_RUNNING` jobs is skipped while any other firm has work waiting. If only one firm has work, it gets the whole pool, so capacity is not wasted. Tested in `tests/test_jobs.py::test_fair_claiming_prefers_firm_not_recently_served`.
* **Global OCR concurrency** (implemented). A process-wide semaphore (`PD_OCR_CONCURRENCY`) caps simultaneous OCR pages. In production each OCR pod has a fixed slot count.
* **Bounded work per item** (implemented):
  * 20 MB per file, 60 pages per PDF, 40 MP per image;
  * 60 s Tesseract timeout per page;
  * at most 25 low-confidence line re-reads per page;
  * 50 documents per client and 50 files per batch.
* **Per-firm budget** (production). A token bucket of OCR pages per minute per firm, sized by plan. Excess work waits in the firm's own sub-queue and does not block the shared one.
* **Priority lanes** (production). Small and interactive uploads (1 to 3 pages) go into a fast lane. Bulk batches are split into page tasks so a 60-page scan does not hold a worker for minutes.

## 7. Detecting a growing backlog or slower queries

| Signal | Source (prototype) | Alert (production) |
|---|---|---|
| Queue depth per stage and per firm | `/api/ops/metrics` → `backlog` | depth above 5 minutes of capacity for 10 minutes |
| Oldest queued job age | `backlog[].oldest_age_s` | over 5 min (ready-time SLO at risk) |
| Processing time per stage | `job_latency_last_hour` (p50, max) | p95 extract time up 50% from its 7-day baseline |
| Retry and failure rate by stage and code | `job_events`, `failed_documents` | retry rate over 5% or any burst of `ocr_unavailable` |
| Query latency p50/p95, cache hit ratio | `query_log` → `queries_last_hour` | p95 over 1.5 s; hit ratio falling sharply |
| Not-found rate | answer status in chat history | a jump after a deploy points to a retrieval regression |

## 8. When OCR or a model dependency is slow or unavailable

* **OCR timeout or missing binary.** This raises `OcrUnavailable`, which is classed as transient. The job goes back to `queued` with exponential backoff (2 s, 4 s, …) up to `MAX_ATTEMPTS = 3`, then `failed` with `error_stage = extract` and `retryable = 1`, so the reviewer can press Retry once the dependency recovers. No infinite loop.
* **Other jobs keep going.** Text-layer documents never call OCR, so they keep flowing. Search reads only `ready` documents, so questions keep working while OCR is degraded. The answer lists files that are not yet searchable.
* **Production circuit breaker.** After N consecutive OCR failures, stop claiming OCR jobs for 60 s rather than burning retries. Show "processing delayed" in the UI.
* **Models.** The prototype calls no hosted model: answers are extractive, so there is no model outage to handle. If a hosted OCR or a model is added later (for example, escalating low-confidence handwriting to a cloud OCR, or generating a summary), it must sit behind the same timeout, retry and fallback rules: on failure the system keeps the local Tesseract reading with its review flags, or the extractive answer.

## 9. Storage, indexing and cost trade-offs

| Decision | Chosen for the prototype | Why | At scale |
|---|---|---|---|
| OCR engine | Tesseract 5, local | free, CPU-only, gives word boxes and confidences | keep as the default; send only low-confidence regions to a paid cloud OCR (billed per page) under a per-firm budget |
| One pipeline vs three | one layout pass over word boxes from either the text layer or OCR | the same table and field logic serves clean text, dense tables and scans, and is tested once | same |
| Search units | sentences, clauses, key-value lines and table rows (with headers), with the clause and section kept as context | a match points at one clause, and no question ever sends a whole agreement as context | same |
| Ranking | BM25 recall, then a coverage re-rank by term rarity | explainable, no model cost, finds the buried clause in the fixtures | add embeddings as a second recall channel (adds an embedding call per unit at index time plus vector storage) when paraphrase recall matters |
| Answers | extractive (quotes and extracted values) | cannot invent facts, every sentence is cited, no per-query model cost | optionally an LLM over the retrieved, cited passages, with citations enforced and the extractive answer as the fallback |
| Index store | SQLite FTS5 in the same file | zero operations, transactional with the document status | Postgres FTS partitioned by firm (simplest) or OpenSearch (when the corpus outgrows a single Postgres) |
| Cache | table keyed by firm, client and generation | reuse is visible and invalidation is exact | Redis with LRU eviction, same key |
| Extraction output | JSON per document plus normalised parties and line items | the JSON is the export contract; the tables serve fact questions | same; the JSON moves to the object store, the tables stay in Postgres |
| Page images | rendered on demand from the original PDF | no storage cost | pre-render on extract into the object store and serve through a CDN with signed URLs |

## 10. What the prototype does not do (yet)

* It runs as a single process. Workers are threads, and the database and index are one SQLite file, so throughput is bounded by one machine. The split points are listed in §2.
* Free hosting has ephemeral disks. The demo data is processed at image build time and restored on every cold start (see README, Deployment).
* Invitations show a temporary password once instead of sending an email.
* There is no per-firm OCR page budget yet. Fair claiming and global caps are implemented.
