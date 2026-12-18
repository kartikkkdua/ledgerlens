# Practice Desk

Document intelligence for accounting practices. A firm signs up, creates client workspaces and assigns accountants. Accountants upload a client's invoices, notices and agreements. They see each document transcribed page by page, with tables, parties, line items and totals checks. They can ask plain-language questions that are answered only from that client's documents, with page-level citations that open the original page with the evidence highlighted.

* **Live demo:** https://ledgerlens-n123.onrender.com (free Render instance: the first request after 15 idle minutes takes about a minute while it wakes). The sign-in page has a **Try the demo** panel: one click signs you in as any demo account below, no password needed. The shared password (for the API or the eval script) is in the private submission form.
* **Design:** [HLD/](HLD/) (system, scale, capacity, trade-offs) and [LLD/](LLD/) (API, data model, access checks, jobs, extraction, search, sequence diagram).
* **Evaluation:** [EVALUATION.md](EVALUATION.md) (21 repeatable checks plus the implementation note) and [eval/RESULTS.md](eval/RESULTS.md) (latest run).

## Demo accounts (seeded on first start)

| Email | Firm | Role | Can open |
|---|---|---|---|
| `owner@abacuslane.example` | Abacus Lane Accountants (demo) | owner | all 4 clients, firm admin, queue metrics |
| `maya@abacuslane.example` | Abacus Lane Accountants (demo) | accountant | Juniper Transit, Cedar Fulfilment, OCR & Recovery Lab |
| `dev@abacuslane.example` | Abacus Lane Accountants (demo) | accountant | Meridian Venue Works only |
| `juniper.user@client.example` | Abacus Lane Accountants (demo) | client user | Juniper Transit only |
| `solo@brightwater.example` | Brightwater Tax Studio (demo) | owner (solo practice) | Pine Studio |

Every account uses one password, taken from `PD_DEMO_PASSWORD`. If that variable is unset, a random password is generated and printed once to the server log.

With `PD_DEMO_LOGIN=1` (set in `render.yaml`), the sign-in page also offers one-click sign-in as each of these accounts:

* No password is shown or needed.
* The endpoint (`POST /api/auth/demo-login`) accepts only these fixed demo e-mails, never a real sign-up.
* It is off by default.
* Anyone with the URL can use the demo firms. Their data is fictional and is restored on every restart.

All firm, person and company names are fictional, and all e-mail domains are reserved `.example` domains. The files in `fixtures/` are the synthetic demo fixtures provided with the assignment.

## Walkthrough of the requested demonstrations

1. **Text and scanned invoices.**
   * Sign in as Maya → **Juniper Transit**.
   * Open `01_text_invoice.pdf` (text) and `02_timber_handwritten_scan.pdf` (scan), and go to **Structured data**. You will see line items, totals as printed, and a reconciliation table. The timber scan shows a 75.00 gap between net + IGST and the printed amount due.
   * The **Warnings** and **Transcript** tabs show pen notes as handwritten lines, each with its confidence. On this low-resolution scan the note is read only in part ("Recheck freight - halt for veview"), so it is flagged *Ambiguous* for review rather than presented as fact.
   * For a cleanly read note, open `timber_invoice_handwritten_page.png` in **OCR & Recovery Lab**: it reads "Recheck Freight - hold For review".
   * Sam's **Pine Studio** has the scanned PNG invoice. Its rows add up to 3,240 against a printed 3,250, and it shows "Recheck freight" read cleanly next to a scribble flagged *Illegible*.
   * The Meridian registration scan reads "Manufacturer COPY - not the seller".
2. **The long agreement.**
   * **Cedar Fulfilment → Ask**: "What is the claim deadline for a delayed temperature-controlled shipment?"
   * The answer quotes §13.2 on page 13 (14 calendar days). The 30-day clause on page 1 is shown as a conflicting provision, with the override wording.
   * Click the citation to open page 13 with the clause highlighted.
   * Then ask "What interest rate applies to late payment of invoices?". The answer is **Not found in the indexed documents**.
3. **Upload while querying, duplicates, a bad file.**
   * Upload a file in one tab and ask questions in another. While a file is Queued or Processing, answers come from the ready documents, and the answer lists the processing file as not yet searchable. Once it is Ready, it appears in the evidence.
   * Uploading the same bytes again returns the existing document (`duplicate`) with no new search hits.
   * In **OCR & Recovery Lab**, `corrupted_invoice_expected_failure.pdf` is *Failed at extract (unreadable_file)* while the other files are Ready.
   * The upload box has a demo option that fails extraction or indexing once (or crashes mid-index) to show the retry path. See the **Processing** tab on the document.
4. **Evaluation.** See [EVALUATION.md](EVALUATION.md).
5. **Two firms, isolation.**
   * Ask the steel question as Maya in **Juniper** and as Dev in **Meridian**, using separate browser sessions:
     * Juniper bought from the mill (Northforge Steelworks is seller and manufacturer).
     * Meridian bought from a distributor (Rivetlane Metals Distribution). The manufacturer is Arcbeam Rolling Works, whose GSTIN is cited from the registration record.
   * Open a Juniper citation link as Dev: **403**, same firm but not assigned. Open it as Sam: **404**, another firm.
   * Sam can ask Pine Studio questions while Abacus Lane uploads.

## Run locally

Requirements: Python 3.12+ and Tesseract 5 with English language data. The orientation data (`osd`) is optional but recommended.

```bash
# macOS:          brew install tesseract
# Debian/Ubuntu:  sudo apt-get install tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env            # optional; set PD_DEMO_PASSWORD
export PD_DEMO_PASSWORD=choose-a-password
uvicorn practice_desk.api:app --port 8000
# open http://localhost:8000
```

On first start the app creates `./data/`, seeds the demo firms and queues the fixture uploads. They are processed in about 15 seconds. Delete `./data/` to start over.

### Docker

```bash
docker build -t practice_desk .
docker run -p 8000:8000 -e PD_DEMO_PASSWORD=choose-a-password -v pd-data:/data practice_desk
```

### Tests and evaluation

```bash
python -m pytest -q             # 39 tests: extraction, jobs/dedup/retries, access, search/cache
python eval/run_eval.py         # 21 end-to-end checks on a fresh instance → eval/out/results.md
```

## Deployment

**Render (free web service).** `render.yaml` is a blueprint for one Docker web service with a `/healthz` health check, one worker thread and secure cookies.

1. In Render, choose New → Blueprint and select this repository.
2. Enter `PD_DEMO_PASSWORD` when prompted.

The free instance sleeps after 15 minutes idle and takes about a minute to wake. It is small (0.1 CPU, 512 MB), which affects processing time:

* Text PDFs process in seconds.
* A scanned page can take a few minutes.

To run the evaluation against it:

```bash
python eval/run_eval.py --base-url <url> --password <pw> --wait 900
```

**The demo data is processed when the image is built** (`practice_desk/prebuild.py`). A fresh container copies it into its empty data directory and is ready at once, even on hosts whose disk is wiped on every restart. At start-up the demo accounts get the password from `PD_DEMO_PASSWORD`.

**Any other container host.**

* The image is a single container: API, background workers and UI. It listens on `$PORT` (default 8000) and stores everything under `PD_DATA_DIR` (default `/data`). Any container host with roughly 1 vCPU and 1 GB of memory works.
* Set `PD_DEMO_PASSWORD` as a secret.
* Set `PD_SECURE_COOKIES=1` behind HTTPS.
* Without a persistent volume, uploads and chats are lost when the host restarts or redeploys the container. The next start restores the pre-processed demo data.

## Configuration

All settings are environment variables. See [.env.example](.env.example) and `practice_desk/config.py`. No secrets are committed. The only secret is the demo password, and it is read from the environment.

## Input limits

| Limit | Value | Behaviour |
|---|---|---|
| File types | PDF, PNG, JPEG, decided from the file's bytes | anything else is rejected at upload (`unsupported_type`) |
| File size | 20 MB | rejected at upload (`file_too_large`) |
| Empty file | — | rejected at upload (`empty_file`) |
| PDF pages | 60 | accepted, then Failed at extract (`unreadable_file`: page limit) |
| Image size | 40 megapixels | Failed at extract |
| Damaged, truncated or password-protected PDF | — | Failed at extract (`unreadable_file`), not retryable |
| Documents per client workspace | 50 | further uploads rejected (`client_document_limit`) |
| Files per batch | 50 | 413 |
| OCR time | 60 s per page | treated as a transient failure; retried up to 3 attempts |

## How it works (short version)

* **Extraction** ([LLD/extraction.md](LLD/extraction.md)).
  * Routing is per page: text layer when present, Tesseract OCR otherwise, and both on mixed pages. All routes produce words with boxes.
  * One layout pass rebuilds reading order (two-column boxes left then right), tables (rows keep the header's column order), sections and fields.
  * Invoices get vendor, number, date, currency, line items (description, quantity, unit price, amount; `null` when absent) and totals.
  * Totals are reconciled and mismatches reported, never corrected.
  * Low-confidence, illegible and handwritten regions are flagged with boxes.
  * Every value carries document id, page, bbox and the exact anchor line.
* **Background processing** ([LLD/jobs-retries-dedup.md](LLD/jobs-retries-dedup.md)).
  * Upload returns `202` with a document id at once.
  * Status moves Queued → Processing (extract, then index) → Ready or Failed, and a failure says whether extraction or indexing failed.
  * Jobs are rows in SQLite. They are claimed fairly across firms, retried at most 3 times with backoff, and re-queued after a restart.
  * Each stage is idempotent.
  * Deduplication is by `(client, sha256)`.
* **Search and answers** ([LLD/search-and-citations.md](LLD/search-and-citations.md)).
  * Clause-, line- and row-level units go into FTS5 BM25, followed by a coverage re-rank.
  * Answers are extractive and cited. "Not found" is returned when the evidence does not cover the question. Conflicting clauses are shown side by side.
  * Supplier, manufacturer and GSTIN questions are answered from extracted party records, so roles stay separate.
  * Repeat questions reuse a cached answer keyed by firm, client and index generation. A new document becoming ready invalidates it.
* **Tenancy** ([LLD/access-control.md](LLD/access-control.md)).
  * The firm comes from the session.
  * Every route checks client access: 404 for another firm, 403 for unassigned.
  * Signup always creates a new firm.

## API

The full contract, including the extraction JSON export, is in [LLD/api.md](LLD/api.md). Quick example:

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"maya@abacuslane.example","password":"'"$PD_DEMO_PASSWORD"'"}' | python -c 'import sys,json;print(json.load(sys.stdin)["token"])')
curl -s localhost:8000/api/me -H "Authorization: Bearer $TOKEN"
curl -s -X POST localhost:8000/api/clients/<client_id>/documents -H "Authorization: Bearer $TOKEN" -F files=@invoice.pdf
curl -s localhost:8000/api/documents/<document_id>/extraction -H "Authorization: Bearer $TOKEN"
curl -s -X POST localhost:8000/api/clients/<client_id>/chat -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"question":"Who supplied our steel?"}'
```

## Repository layout

```
practice_desk/
  api.py            HTTP routes (FastAPI)
  auth.py           sessions, roles, the access checks
  ingest.py         upload validation, dedup, enqueue
  worker.py         job claiming (fair), stages, retries, recovery
  extract/          sources (text layer / OCR routing), ocr, layout, fields, pipeline
  search/           index (search units), retrieve (BM25 + re-rank), facts (parties), answer (+cache)
  db.py, config.py, seed.py, static/ (UI)
tests/              pytest suite
eval/               run_eval.py, make_samples.py, RESULTS.md
HLD/  LLD/          design documents
fixtures/           demo fixtures (synthetic)
```

## Tools and libraries used

| Tool | Version | Used for |
|---|---|---|
| Python, FastAPI, Uvicorn, python-multipart | see `requirements.txt` | web API and file upload |
| SQLite with FTS5 (Python standard library) | | storage, job queue, full-text index (BM25) |
| PyMuPDF | 2.2 | PDF text layer with word coordinates, page rendering |
| Tesseract OCR | 5.x, via pytesseract | OCR of scans and photos, orientation detection |
| Pillow | | image handling |
| pytest, httpx | | tests and evaluation |

No hosted AI model, OCR service or other external API is called at runtime. Answers are built only from the indexed documents.
