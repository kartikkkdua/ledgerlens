"""Background processing: a small pool of threads that claim jobs from SQLite.

Job life cycle (one row per document+stage):
    queued -> running -> done
                      -> queued (transient error, attempts < max, with backoff)
                      -> failed (permanent error, or attempts exhausted)
Stages: extract (file -> extraction JSON + parties + line items), then
index (extraction -> search chunks; marks the document ready).

Guarantees
  * each stage writes its output in one transaction after deleting that
    stage's previous output for the document, so a retry never duplicates
  * search only reads documents whose status is 'ready'; partially written
    chunks from a crashed attempt are invisible and get replaced
  * claiming is fair across firms: a firm already running FIRM_MAX_RUNNING
    jobs is skipped while another firm has work, and the firm served longest
    ago goes first (work-conserving: if only one firm has work it gets all
    the threads)
  * on start-up, jobs left 'running' by a dead process are re-queued
"""
from __future__ import annotations

import json
import logging
import threading
import time
import traceback

from . import config, db
from .extract.ocr import OcrUnavailable
from .extract.pipeline import extract
from .extract.sources import Unreadable
from .ingest import file_dir, original_path
from .search.index import build_chunks, insert_chunks

log = logging.getLogger("practice_desk.worker")
EXTRACTOR_VERSION = "layout-v1+tesseract"


class TransientError(RuntimeError):
    pass


_stop = threading.Event()
_threads: list[threading.Thread] = []


# ------------------------------------------------------------------ claim ---
def recover_stale(lease_s: float | None = None) -> int:
    """Re-queue running jobs whose lease expired (or all of them at start-up)."""
    cutoff = db.now() - (lease_s if lease_s is not None else config.JOB_LEASE_S)
    with db.tx() as conn:
        rows = conn.execute("SELECT id, document_id, stage FROM jobs WHERE status='running' AND locked_at < ?",
                            (cutoff,)).fetchall()
        for r in rows:
            conn.execute("UPDATE jobs SET status='queued', locked_by=NULL, next_run_at=?, updated_at=? WHERE id=?",
                         (db.now(), db.now(), r["id"]))
            conn.execute("UPDATE documents SET status='queued', updated_at=? WHERE id=? AND status='processing'",
                         (db.now(), r["document_id"]))
            db.event(conn, r["document_id"], r["stage"], "requeued", "worker lease expired / process restarted")
    return len(rows)


CLAIM_FAIR = """
SELECT j.id FROM jobs j
WHERE j.status='queued' AND j.next_run_at <= :now
  AND (SELECT COUNT(*) FROM jobs r WHERE r.status='running' AND r.firm_id=j.firm_id) < :cap
ORDER BY COALESCE((SELECT MAX(s.started_at) FROM jobs s WHERE s.firm_id=j.firm_id), 0), j.created_at
LIMIT 1
"""
CLAIM_ANY = """
SELECT j.id FROM jobs j WHERE j.status='queued' AND j.next_run_at <= :now
ORDER BY j.created_at LIMIT 1
"""


def claim(worker_id: str):
    with db.tx() as conn:
        now = db.now()
        row = conn.execute(CLAIM_FAIR, {"now": now, "cap": config.FIRM_MAX_RUNNING}).fetchone()
        if row is None:
            # only capped firms have work: nobody else is waiting, so use the capacity
            other_waiting = conn.execute(
                "SELECT COUNT(DISTINCT firm_id) FROM jobs WHERE status='queued' AND next_run_at <= ?", (now,)
            ).fetchone()[0]
            if other_waiting <= 1:
                row = conn.execute(CLAIM_ANY, {"now": now}).fetchone()
        if row is None:
            return None
        conn.execute(
            """UPDATE jobs SET status='running', attempts=attempts+1, locked_by=?, locked_at=?, started_at=?,
                              updated_at=? WHERE id=?""",
            (worker_id, now, now, now, row["id"]),
        )
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        conn.execute("UPDATE documents SET status='processing', stage=?, updated_at=? WHERE id=?",
                     (job["stage"], now, job["document_id"]))
        db.event(conn, job["document_id"], job["stage"], "running", f"attempt {job['attempts']} on {worker_id}")
        return job


# ------------------------------------------------------------------ stages ---
def _maybe_fault(job, point: str) -> None:
    """Fault injection for the recovery demo: 'transient_once:<stage>' fails the
    first attempt of that stage; 'partial_once:index' writes half the chunks,
    commits them, then fails, to prove retries clean up after themselves."""
    f = job["fault"] or ""
    if not config.ENABLE_FAULT_INJECTION or not f or job["attempts"] > 1:
        return
    if f == f"transient_once:{job['stage']}" and point == "start":
        raise TransientError(f"simulated transient failure in {job['stage']} (attempt {job['attempts']})")


def run_extract(job) -> None:
    doc = db.q1("SELECT * FROM documents WHERE id=?", job["document_id"])
    if doc is None:
        return
    _maybe_fault(job, "start")
    data = original_path(doc).read_bytes()

    def progress(i, n):
        db.connect().execute("UPDATE documents SET progress=?, updated_at=? WHERE id=?",
                             (f"page {i}/{n}", db.now(), doc["id"]))

    result, upright = extract(data, doc["mime"], on_page=progress)
    if upright is not None:
        upright.convert("RGB").save(file_dir(doc["firm_id"], doc["client_id"], doc["id"]) / "page-1.png")
    result["document_id"] = doc["id"]
    result["filename"] = doc["filename"]
    result["sha256"] = doc["sha256"]
    with db.tx() as conn:
        # replace, never append: a retry after a partial write converges
        conn.execute("DELETE FROM parties WHERE document_id=?", (doc["id"],))
        conn.execute("DELETE FROM line_items WHERE document_id=?", (doc["id"],))
        conn.execute(
            """INSERT OR REPLACE INTO extractions(document_id, firm_id, client_id, extractor_version, result_json, created_at)
               VALUES (?,?,?,?,?,?)""",
            (doc["id"], doc["firm_id"], doc["client_id"], EXTRACTOR_VERSION, json.dumps(result), db.now()),
        )
        for p in result["parties"]:
            conn.execute(
                """INSERT INTO parties(document_id, firm_id, client_id, role, name, aliases_json, gstin, gstin_valid,
                                       citations_json) VALUES (?,?,?,?,?,?,?,?,?)""",
                (doc["id"], doc["firm_id"], doc["client_id"], p["role"], p["name"], json.dumps(p["aliases"]),
                 p["gstin"], None if p["gstin_format_valid"] is None else int(p["gstin_format_valid"]),
                 json.dumps(p["citations"])),
            )
        for it in (result.get("invoice") or {}).get("line_items", []):
            conn.execute(
                """INSERT INTO line_items(document_id, firm_id, client_id, idx, page, description, quantity, unit_price,
                                          amount, bbox_json) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (doc["id"], doc["firm_id"], doc["client_id"], it["index"], it["page"], it["description"],
                 it["quantity"], it["unit_price"], it["amount"], json.dumps(it["bbox"])),
            )
        conn.execute("UPDATE documents SET page_count=?, doc_type=?, title=?, progress=NULL, updated_at=? WHERE id=?",
                     (result["page_count"], result["doc_type"], result["title"][:200], db.now(), doc["id"]))
        _finish(conn, job, "extract")
        t = db.now()
        conn.execute(
            """INSERT INTO jobs(id, document_id, firm_id, client_id, stage, status, attempts, max_attempts, next_run_at,
                                fault, created_at, updated_at)
               VALUES (?,?,?,?, 'index', 'queued', 0, ?, ?, ?, ?, ?)
               ON CONFLICT(document_id, stage) DO UPDATE SET status='queued', attempts=0, next_run_at=excluded.next_run_at,
                   last_error=NULL, updated_at=excluded.updated_at""",
            (db.new_id("job"), doc["id"], doc["firm_id"], doc["client_id"], config.MAX_ATTEMPTS, t, job["fault"], t, t),
        )
        conn.execute("UPDATE documents SET status='queued', stage='index', updated_at=? WHERE id=?", (t, doc["id"]))
        db.event(conn, doc["id"], "index", "queued")


def run_index(job) -> None:
    doc = db.q1("SELECT * FROM documents WHERE id=?", job["document_id"])
    if doc is None:
        return
    _maybe_fault(job, "start")
    ext = db.q1("SELECT result_json FROM extractions WHERE document_id=?", doc["id"])
    if ext is None:
        raise TransientError("extraction output missing; extract stage must run first")
    chunks = build_chunks(json.loads(ext["result_json"]))
    if job["fault"] == "partial_once:index" and job["attempts"] == 1 and config.ENABLE_FAULT_INJECTION:
        with db.tx() as conn:  # committed partial output, document still not ready
            insert_chunks(conn, doc["id"], doc["firm_id"], doc["client_id"], chunks[: len(chunks) // 2])
        raise TransientError(f"simulated crash after writing {len(chunks) // 2} of {len(chunks)} chunks")
    with db.tx() as conn:
        conn.execute("DELETE FROM chunks WHERE document_id=?", (doc["id"],))
        insert_chunks(conn, doc["id"], doc["firm_id"], doc["client_id"], chunks)
        t = db.now()
        conn.execute("""UPDATE documents SET status='ready', stage='index', ready_at=?, updated_at=?, error_stage=NULL,
                        error_code=NULL, error_message=NULL, retryable=NULL WHERE id=?""", (t, t, doc["id"]))
        # new searchable content: every cached answer for this client is now stale
        conn.execute("UPDATE clients SET index_generation = index_generation + 1 WHERE id=?", (doc["client_id"],))
        _finish(conn, job, "index", detail=f"{len(chunks)} search units")
        db.event(conn, doc["id"], None, "ready")


def _finish(conn, job, stage: str, detail: str = "") -> None:
    t = db.now()
    conn.execute("UPDATE jobs SET status='done', locked_by=NULL, finished_at=?, updated_at=?, last_error=NULL WHERE id=?",
                 (t, t, job["id"]))
    db.event(conn, job["document_id"], stage, "done", detail)


def _fail(job, exc: BaseException) -> None:
    permanent = isinstance(exc, Unreadable)
    code = "unreadable_file" if permanent else ("ocr_unavailable" if isinstance(exc, OcrUnavailable) else
                                                "transient_error" if isinstance(exc, TransientError) else
                                                "processing_error")
    msg = str(exc)[:500] or type(exc).__name__
    t = db.now()
    with db.tx() as conn:
        cur = conn.execute("SELECT attempts, max_attempts FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if cur is None:
            return
        if not permanent and cur["attempts"] < cur["max_attempts"]:
            delay = config.RETRY_BASE_S * (2 ** (cur["attempts"] - 1))
            conn.execute("""UPDATE jobs SET status='queued', locked_by=NULL, next_run_at=?, last_error=?, updated_at=?
                            WHERE id=?""", (t + delay, f"{code}: {msg}", t, job["id"]))
            conn.execute("UPDATE documents SET status='queued', updated_at=? WHERE id=?", (t, job["document_id"]))
            db.event(conn, job["document_id"], job["stage"], "retry_scheduled",
                     f"{code}: {msg} -> retry {cur['attempts'] + 1}/{cur['max_attempts']} in {delay:.0f}s")
        else:
            conn.execute("""UPDATE jobs SET status='failed', locked_by=NULL, last_error=?, finished_at=?, updated_at=?
                            WHERE id=?""", (f"{code}: {msg}", t, t, job["id"]))
            conn.execute("""UPDATE documents SET status='failed', error_stage=?, error_code=?, error_message=?,
                            retryable=?, progress=NULL, updated_at=? WHERE id=?""",
                         (job["stage"], code, msg, 0 if permanent else 1, t, job["document_id"]))
            why = "not retryable" if permanent else f"gave up after {cur['attempts']} attempts"
            db.event(conn, job["document_id"], job["stage"], "failed", f"{code}: {msg} ({why})")


def run_one(worker_id: str = "inline") -> bool:
    job = claim(worker_id)
    if job is None:
        return False
    try:
        if job["stage"] == "extract":
            run_extract(job)
        else:
            run_index(job)
    except Exception as e:  # noqa: BLE001 - every failure is recorded on the job
        log.warning("job %s (%s) failed: %s", job["id"], job["stage"], e)
        log.debug(traceback.format_exc())
        _fail(job, e)
    return True


def retry_document(document_id: str) -> str:
    """Manual retry of a failed, retryable document: re-runs only the failed stage."""
    with db.tx() as conn:
        doc = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        if doc is None or doc["status"] != "failed":
            return "not_failed"
        if not doc["retryable"]:
            return "not_retryable"
        t = db.now()
        conn.execute("""UPDATE jobs SET status='queued', attempts=0, next_run_at=?, last_error=NULL, fault=NULL,
                        updated_at=? WHERE document_id=? AND stage=?""", (t, t, document_id, doc["error_stage"]))
        conn.execute("UPDATE documents SET status='queued', stage=?, updated_at=? WHERE id=?",
                     (doc["error_stage"], t, document_id))
        db.event(conn, document_id, doc["error_stage"], "manual_retry")
    return "queued"


def drain(timeout_s: float = 120) -> None:
    """Run jobs inline until none are runnable (tests and seeding)."""
    end = time.time() + timeout_s
    while time.time() < end:
        if run_one():
            continue
        pending = db.q1("SELECT MIN(next_run_at) AS t, COUNT(*) AS n FROM jobs WHERE status IN ('queued','running')")
        if not pending or not pending["n"]:
            return
        time.sleep(max(0.05, min(1.0, (pending["t"] or time.time()) - time.time())))


def _loop(worker_id: str) -> None:
    db.init()
    while not _stop.is_set():
        try:
            if not run_one(worker_id):
                _stop.wait(config.POLL_INTERVAL_S)
        except Exception:  # noqa: BLE001 - keep the worker alive
            log.exception("worker loop error")
            _stop.wait(1.0)


def start(n: int | None = None) -> None:
    db.init()
    recover_stale(lease_s=0)  # single process: anything 'running' belonged to a dead worker
    _stop.clear()
    for i in range(n or config.WORKER_THREADS):
        t = threading.Thread(target=_loop, args=(f"worker-{i + 1}",), daemon=True)
        t.start()
        _threads.append(t)


def stop() -> None:
    _stop.set()
    for t in _threads:
        t.join(timeout=10)
    _threads.clear()
