"""Upload acceptance: validate, deduplicate, store, enqueue. Never extracts.

Rules
  * type is decided from the file's bytes (magic numbers), not its name
  * same bytes in the same client workspace -> the existing document is
    returned (duplicate=true); no new row, no new job, no new search hits
  * same filename, different bytes -> a new document (identity is the hash)
  * at most MAX_DOCS_PER_CLIENT documents per client workspace
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from . import config, db
from .extract.pipeline import sniff

EXT = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}


@dataclass
class Rejected:
    filename: str
    code: str
    message: str


def file_dir(firm_id: str, client_id: str, doc_id: str) -> Path:
    return config.FILES_DIR / firm_id / client_id / doc_id


def original_path(doc) -> Path:
    return file_dir(doc["firm_id"], doc["client_id"], doc["id"]) / ("original" + EXT.get(doc["mime"], ".bin"))


def validate(filename: str, data: bytes) -> tuple[str | None, Rejected | None]:
    if not data:
        return None, Rejected(filename, "empty_file", "The file is empty.")
    if len(data) > config.MAX_FILE_BYTES:
        return None, Rejected(filename, "file_too_large",
                              f"{len(data)} bytes; the limit is {config.MAX_FILE_BYTES} bytes.")
    mime = sniff(data)
    if mime is None:
        return None, Rejected(filename, "unsupported_type", "Only PDF, PNG and JPEG files are accepted.")
    return mime, None


def accept(*, firm_id: str, client_id: str, user_id: str, filename: str, data: bytes,
           batch_id: str | None = None, fault: str | None = None) -> dict:
    """Returns {"document_id", "job_id", "status", "duplicate"} or {"rejected": ...}."""
    mime, rej = validate(filename, data)
    if rej:
        return {"filename": filename, "rejected": True, "code": rej.code, "message": rej.message}
    sha = hashlib.sha256(data).hexdigest()
    safe_name = os.path.basename(filename or "upload")[:200] or "upload"
    with db.tx() as conn:
        existing = conn.execute(
            "SELECT id, status FROM documents WHERE client_id=? AND sha256=?", (client_id, sha)
        ).fetchone()
        if existing:
            db.event(conn, existing["id"], None, "duplicate_upload", f"same bytes uploaded again as '{safe_name}'")
            return {"filename": safe_name, "document_id": existing["id"], "status": existing["status"],
                    "duplicate": True, "sha256": sha}
        count = conn.execute("SELECT COUNT(*) FROM documents WHERE client_id=?", (client_id,)).fetchone()[0]
        if count >= config.MAX_DOCS_PER_CLIENT:
            return {"filename": safe_name, "rejected": True, "code": "client_document_limit",
                    "message": f"This client workspace already has {count} documents "
                               f"(limit {config.MAX_DOCS_PER_CLIENT}). Delete one to upload more."}
        doc_id = db.new_id("doc")
        job_id = db.new_id("job")
        t = db.now()
        d = file_dir(firm_id, client_id, doc_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / ("original" + EXT[mime])
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)  # the file exists before the row commits
        conn.execute(
            """INSERT INTO documents(id, firm_id, client_id, batch_id, filename, mime, size, sha256, status, stage,
                                     uploaded_by, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?, 'queued', 'extract', ?, ?, ?)""",
            (doc_id, firm_id, client_id, batch_id, safe_name, mime, len(data), sha, user_id, t, t),
        )
        conn.execute(
            """INSERT INTO jobs(id, document_id, firm_id, client_id, stage, status, attempts, max_attempts,
                                next_run_at, fault, created_at, updated_at)
               VALUES (?,?,?,?, 'extract', 'queued', 0, ?, ?, ?, ?, ?)""",
            (job_id, doc_id, firm_id, client_id, config.MAX_ATTEMPTS, t,
             fault if config.ENABLE_FAULT_INJECTION else None, t, t),
        )
        db.event(conn, doc_id, "extract", "queued", f"{safe_name} ({mime}, {len(data)} bytes)")
    return {"filename": safe_name, "document_id": doc_id, "job_id": job_id, "status": "queued",
            "duplicate": False, "sha256": sha}


def delete_document(doc) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM documents WHERE id=?", (doc["id"],))
        conn.execute("UPDATE clients SET index_generation = index_generation + 1 WHERE id=?", (doc["client_id"],))
    d = file_dir(doc["firm_id"], doc["client_id"], doc["id"])
    if d.exists():
        for p in d.iterdir():
            p.unlink(missing_ok=True)
        d.rmdir()
