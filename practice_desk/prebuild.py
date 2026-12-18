"""Build-time step: seed the demo firms and process every fixture, so the image
ships a ready database. Run with PD_DATA_DIR pointing at the output folder:

    PD_DATA_DIR=/app/prebuilt python -m practice_desk.prebuild

The demo password used here is random and thrown away; the real one is set
at start-up from PD_DEMO_PASSWORD (seed.reset_demo_passwords).
"""
from __future__ import annotations

import sys

from . import db, seed, worker


def main() -> int:
    db.init()
    seed.seed_demo()
    worker.drain(timeout_s=1800)
    rows = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM documents GROUP BY status")}
    print("prebuilt demo documents:", rows)
    if rows.get("queued") or rows.get("processing"):
        return 1
    with db.tx() as conn:  # nothing session-like ships in the image
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM query_cache")
        conn.execute("DELETE FROM query_log")
    conn = db.connect()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
