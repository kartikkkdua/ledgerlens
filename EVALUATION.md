# Evaluation and implementation note

## How to reproduce

```bash
pip install -r requirements-dev.txt        # Tesseract 5 must be installed (see README)
python -m pytest -q                        # 39 automated tests, about 1 minute
python eval/run_eval.py                    # 21 end-to-end checks on a fresh local instance, about 30 s
python eval/run_eval.py --base-url <url> --password <demo password>   # the same checks against a deployment
python eval/run_eval.py --base-url <url> --demo-login --wait 900      # ... using one-click demo sign-in (no password)
```

The eval script starts from an empty database:

1. It seeds the two demo firms with background workers on, as in production.
2. It waits for the fixtures to be processed.
3. It runs every check over HTTP, with a separate login session per user.
4. It writes `eval/out/results.md` and `eval/out/results.json`.
5. It deletes the documents it uploaded, so it can be re-run against a long-lived deployment without filling the workspace.

Uploads in the eval use a freshly generated invoice each run (`eval/make_samples.py`), so recovery and cache checks never collide with deduplication.

The latest snapshots are [eval/RESULTS.md](eval/RESULTS.md) (**21/21 passed** against the Docker image) and [eval/RESULTS-live.md](eval/RESULTS-live.md) (**21/21 passed** against the live demo on Render's free tier, release v1.0). The table there has the full input, expected and observed values.

## The checks

| ID | Area | What it proves |
|---|---|---|
| E1 | extraction | selectable-text invoice: number, vendor, currency, rows; handling charge is counted outside the rows; all totals reconcile |
| E2 | extraction | scanned PNG: rows read by OCR; printed total 3,250 kept against computed 3,240, mismatch reported; pen note "Recheck freight" read, scribble flagged illegible |
| E3 | extraction | two-page handwritten-annotated scan: 24 rows; 75.00 gap found between net + IGST and the printed amount due; misread GSTIN replaced by the clean repeated copy, flagged; pen note read in part ("Recheck freight - halt for veview") and flagged *Ambiguous* |
| E4 | extraction | 173-row register over 7 pages: every row kept with its header columns; B2B / AMEND / CREDIT / B2C sections |
| E5 | extraction | photo rotated 90°: turned upright, 16 rows, page subtotal reconciles, pen note "Recheck Freight - hold for rewew" read |
| E6 | extraction | **unfamiliar layout** generated on the fly (USD, From:/Bill to:, different columns): fields correct, blank quantity is `null` not `0` |
| E7 | extraction | registration scan: registrant, trade-name alias, OCR-normalised GSTIN flagged for review, pen note "Manufacturer COPY - not the seller" read (exact wording varies slightly by Tesseract build) and flagged for review |
| R1 | retrieval | 24-page agreement: the 14-day clause on p.13 §13.2 beats the 30-day clause on p.1. The conflict is shown with the "overrides" wording |
| R2 | retrieval | follow-up "does the notice … or the agreement …": notice says it does not state the deadline; agreement supplies 14 days |
| R3 | retrieval | unanswerable question → "Not found in the indexed documents", no evidence |
| R4 | retrieval + tenancy | the brief's steel question, word for word, in Juniper (Maya) vs Meridian (Dev): different suppliers; Meridian's supplier cited to the bill and the manufacturer's GSTIN to the registration record; no GSTIN is borrowed across parties |
| R5 | retrieval | the brief's Juniper question, word for word: steel, timber and safety-shoe suppliers; timber supplier GSTIN (marked "verify" because it comes from a scan); footwear manufacturer's GSTIN *not established* |
| R6 | retrieval | the brief's two-part Cedar question, word for word: 14-day clause first, the notice's own statement that it does not set the deadline, and the 30-day clause shown as a conflict |
| C1 | reuse | repeat question is a cache hit (same key, about 0.1 ms vs about 3 ms); a new document becoming ready bumps the generation, so the next ask misses and cites the new document |
| P1 | recovery | simulated transient index failure → retry with backoff → Ready on attempt 2 |
| P2 | recovery | simulated crash after committing half the search units → not searchable meanwhile → retry converges to exactly the clean unit count |
| P3 | recovery | 59-byte damaged PDF → Failed at extract (`unreadable_file`), retry refused (409); other files unaffected |
| P4 | dedup | same bytes under another name → `duplicate: true`, same id, same search hits |
| P5 | concurrency | while a new scan processes, questions on ready documents are answered and the scan is listed as not yet searchable; firm B is answered at the same time; after Ready, the new supplier is found |
| A1 | access | Juniper document opened by an unassigned accountant → 403 on every route; by another firm → 404 |
| A2 | access | client user sees only their own workspace and cannot manage the firm |

The automated tests in `tests/` cover:
* deduplication, and same name with different bytes;
* exact status-transition sequences;
* retry limits and manual retry;
* restart recovery;
* fair claiming across firms;
* output validation (null vs zero, totals, GSTIN handling);
* every access route;
* the chat session not crossing clients;
* cache invalidation.

## Implementation note

**Extraction.** Each page is routed on its own:
* a page with a text layer uses that layer (exact, free);
* a page without one is OCR'd with Tesseract;
* a mixed page keeps its text layer and OCRs only its picture areas.

All three produce words with boxes. One layout pass turns those into lines, two-column boxes, tables and sections, and one field pass reads parties, invoice fields, line items and totals.

Trust differs by source:
* OCR words carry confidences;
* low-confidence or illegible regions and pen annotations become review warnings with boxes and are not used as facts;
* row arithmetic (quantity × price = amount) can corroborate a low-confidence reading.

Totals are reconciled and every disagreement is reported, never corrected. Details: [LLD/extraction.md](LLD/extraction.md).

**Search.** Documents are indexed as sentences/clauses, key-value lines and table rows, each with its section path and surrounding clause. FTS5 BM25 gives recall. A re-rank weights each question concept by its rarity in the client's index, which is what puts the buried p.13 clause above the similar p.1 clause. Answers are extractive: quoted passages or extracted party values, each with a page and box citation.

Two rules keep answers honest:
* A question is answered only when one passage covers enough of it and nothing essential is absent from the documents. Otherwise the answer is "Not found in the indexed documents".
* Supplier, manufacturer and GSTIN questions use party records, so the seller, the bill-to party, the manufacturer and the GST registrant stay separate. A GSTIN is never borrowed from another party.

Details: [LLD/search-and-citations.md](LLD/search-and-citations.md).

**Failure handling.** Uploads are acknowledged before any processing. Jobs live in the database:
* transient errors retry with exponential backoff up to 3 attempts;
* unreadable files fail at once and are not retryable;
* each stage replaces its own output in one transaction, so retries never duplicate;
* search reads only `ready` documents, so partial output is never served;
* jobs left running by a dead process are re-queued at start-up.

Details: [LLD/jobs-retries-dedup.md](LLD/jobs-retries-dedup.md).

## Known failures and limitations

* **Handwriting.** Pen notes over printed text are re-read from the ink alone, which works on clean scans ("Recheck Freight - hold For review" at 89) and partly on low-resolution ones. On the 2-page timber scan the note comes out as "Recheck freight - halt for veview" and is flagged *Ambiguous*. Tesseract reads the fully handwritten receiving log only partly. Several counts are flagged as low-confidence. Two counts ("29" and "9") are read as "27" and "7" with confidence high enough not to be flagged per cell. The whole handwritten table therefore carries a `handwritten_table` warning to verify counts against the image, but a reviewer must open it to see the errors. **Next thing I would address:** route handwritten regions (detected by ink colour or low confidence) to a handwriting-capable OCR, bounded per firm, and cross-check handwritten counts against the printed manifest where one exists.
* **Paraphrase recall.** Retrieval is lexical plus a small synonym table. A question phrased with words that appear nowhere in the documents (and are not in the synonym table) can come back "Not found" even when a clause answers it. Adding an embedding recall channel is the planned fix (see HLD §9).
* **Short follow-ups.** A follow-up is recognised by pronouns or comparison words, or by being six words or shorter. A long follow-up without those cues is treated as a new question.
* **Pen-ink detection.** It relies on coloured ink. Black-ink handwriting is not labelled "handwritten", though it still gets confidence flags.
