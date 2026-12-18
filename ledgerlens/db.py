"""SQLite storage (WAL mode). One file holds tenancy, jobs, extraction output,
the full-text index and the query cache, so a restart loses nothing that was
committed. Every query that touches tenant data filters by firm_id AND
client_id; the access layer (auth.py) decides which ids a caller may use."""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

from . import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS firms (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  created_at REAL NOT NULL
);

-- role: owner | admin | accountant | client
-- client members are bound to exactly one client workspace (client_id)
CREATE TABLE IF NOT EXISTS memberships (
  firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner','admin','accountant','client')),
  client_id TEXT REFERENCES clients(id) ON DELETE CASCADE,
  created_at REAL NOT NULL,
  PRIMARY KEY (firm_id, user_id)
);

CREATE TABLE IF NOT EXISTS clients (
  id TEXT PRIMARY KEY,
  firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  index_generation INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS clients_firm ON clients(firm_id);

CREATE TABLE IF NOT EXISTS assignments (
  client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at REAL NOT NULL,
  PRIMARY KEY (client_id, user_id)
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL
);

-- status: queued | processing | ready | failed
-- stage:  extract | index (the stage running or that failed)
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
  client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
  batch_id TEXT,
  filename TEXT NOT NULL,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  status TEXT NOT NULL,
  stage TEXT NOT NULL,
  progress TEXT,
  error_stage TEXT,
  error_code TEXT,
  error_message TEXT,
  retryable INTEGER,
  page_count INTEGER,
  doc_type TEXT,
  title TEXT,
  uploaded_by TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  ready_at REAL,
  UNIQUE (client_id, sha256)
);
CREATE INDEX IF NOT EXISTS documents_client ON documents(firm_id, client_id, status);

-- one row per (document, stage); retries reuse the row
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  stage TEXT NOT NULL CHECK (stage IN ('extract','index')),
  status TEXT NOT NULL CHECK (status IN ('queued','running','done','failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL,
  next_run_at REAL NOT NULL,
  locked_by TEXT,
  locked_at REAL,
  last_error TEXT,
  fault TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  UNIQUE (document_id, stage)
);
CREATE INDEX IF NOT EXISTS jobs_claim ON jobs(status, next_run_at);

CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  stage TEXT,
  event TEXT NOT NULL,
  detail TEXT,
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS job_events_doc ON job_events(document_id);

CREATE TABLE IF NOT EXISTS extractions (
  document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  extractor_version TEXT NOT NULL,
  result_json TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS parties (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  role TEXT NOT NULL,
  name TEXT,
  aliases_json TEXT,
  gstin TEXT,
  gstin_valid INTEGER,
  citations_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS parties_client ON parties(firm_id, client_id);

CREATE TABLE IF NOT EXISTS line_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  page INTEGER NOT NULL,
  description TEXT,
  quantity REAL,
  unit_price REAL,
  amount REAL,
  bbox_json TEXT
);
CREATE INDEX IF NOT EXISTS line_items_client ON line_items(firm_id, client_id);

-- search units: a sentence/clause, a key-value line or a table row
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  page INTEGER NOT NULL,
  ord INTEGER NOT NULL,
  kind TEXT NOT NULL,
  section TEXT,
  text TEXT NOT NULL,
  context TEXT,
  boxes_json TEXT,
  line_ids TEXT
);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(document_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  text, section, content='chunks', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, text, section) VALUES (new.id, new.text, new.section);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text, section) VALUES ('delete', old.id, old.text, old.section);
END;

CREATE TABLE IF NOT EXISTS chat_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content_json TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS query_cache (
  key TEXT PRIMARY KEY,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  generation INTEGER NOT NULL,
  created_at REAL NOT NULL,
  last_hit_at REAL,
  hits INTEGER NOT NULL DEFAULT 0,
  response_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS query_cache_client ON query_cache(firm_id, client_id, created_at);

CREATE TABLE IF NOT EXISTS query_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  firm_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  cache TEXT NOT NULL,
  ms REAL NOT NULL,
  at REAL NOT NULL
);
"""

_local = threading.local()
_init_lock = threading.Lock()
_initialised = False


def connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        _local.conn = conn
    return conn


def init() -> None:
    global _initialised
    with _init_lock:
        if _initialised:
            return
        conn = connect()
        conn.executescript(SCHEMA)
        _initialised = True


def reset_for_tests() -> None:
    global _initialised
    conn = getattr(_local, "conn", None)
    if conn is not None:
        conn.close()
        _local.conn = None
    _initialised = False


@contextmanager
def tx():
    """BEGIN IMMEDIATE ... COMMIT; rolls back on any exception."""
    conn = connect()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def q(sql: str, *args) -> list[sqlite3.Row]:
    return connect().execute(sql, args).fetchall()


def q1(sql: str, *args) -> sqlite3.Row | None:
    return connect().execute(sql, args).fetchone()


def now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def event(conn: sqlite3.Connection, document_id: str, stage: str | None, ev: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO job_events(document_id, stage, event, detail, at) VALUES (?,?,?,?,?)",
        (document_id, stage, ev, detail[:500], now()),
    )
