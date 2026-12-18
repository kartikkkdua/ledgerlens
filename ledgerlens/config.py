"""Runtime settings. Every value can be overridden with an environment variable."""
from __future__ import annotations

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


DATA_DIR = Path(os.environ.get("LL_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
DB_PATH = Path(os.environ.get("LL_DB_PATH", DATA_DIR / "ledgerlens.db"))
FILES_DIR = Path(os.environ.get("LL_FILES_DIR", DATA_DIR / "files"))
# Demo data processed at image build time (see ledgerlens/prebuild.py); copied
# into an empty data directory at start-up so a fresh container is ready at once
PREBUILT_DIR = Path(os.environ["LL_PREBUILT_DIR"]) if os.environ.get("LL_PREBUILT_DIR") else None
FIXTURES_DIR = Path(os.environ.get("LL_FIXTURES_DIR", Path(__file__).resolve().parent.parent / "fixtures"))

# Input limits (documented in README "Input limits")
MAX_FILE_BYTES = _int("LL_MAX_FILE_BYTES", 20 * 1024 * 1024)
MAX_PDF_PAGES = _int("LL_MAX_PDF_PAGES", 60)
MAX_IMAGE_PIXELS = _int("LL_MAX_IMAGE_PIXELS", 40_000_000)
MAX_DOCS_PER_CLIENT = _int("LL_MAX_DOCS_PER_CLIENT", 50)
MAX_FILES_PER_BATCH = _int("LL_MAX_FILES_PER_BATCH", 50)

# Extraction
TEXT_LAYER_MIN_CHARS = _int("LL_TEXT_LAYER_MIN_CHARS", 40)  # fewer -> OCR the page
OCR_RENDER_DPI = _int("LL_OCR_RENDER_DPI", 200)
OCR_PAGE_TIMEOUT_S = _int("LL_OCR_PAGE_TIMEOUT_S", 60)
OCR_WORD_REVIEW_CONF = _float("LL_OCR_WORD_REVIEW_CONF", 70)  # below -> flagged
OCR_NUMBER_REVIEW_CONF = _float("LL_OCR_NUMBER_REVIEW_CONF", 85)  # numbers need more
OCR_ILLEGIBLE_CONF = _float("LL_OCR_ILLEGIBLE_CONF", 40)
OCR_REREAD_LINES_PER_PAGE = _int("LL_OCR_REREAD_LINES_PER_PAGE", 25)

# Worker / jobs
WORKER_THREADS = _int("LL_WORKER_THREADS", 2)
OCR_CONCURRENCY = _int("LL_OCR_CONCURRENCY", 2)  # pages OCR'd at once, process-wide
FIRM_MAX_RUNNING = _int("LL_FIRM_MAX_RUNNING", 1)  # per firm while other firms wait
MAX_ATTEMPTS = _int("LL_MAX_ATTEMPTS", 3)
RETRY_BASE_S = _float("LL_RETRY_BASE_S", 2.0)
JOB_LEASE_S = _int("LL_JOB_LEASE_S", 300)  # a running job older than this is re-queued
POLL_INTERVAL_S = _float("LL_POLL_INTERVAL_S", 0.5)

# Search / cache
CACHE_TTL_S = _int("LL_CACHE_TTL_S", 600)
CACHE_MAX_PER_CLIENT = _int("LL_CACHE_MAX_PER_CLIENT", 200)
RETRIEVER_VERSION = "bm25-clause-v3"

# Auth
SESSION_TTL_S = _int("LL_SESSION_TTL_S", 12 * 3600)
DEMO_PASSWORD = os.environ.get("LL_DEMO_PASSWORD", "")
SEED_DEMO = os.environ.get("LL_SEED_DEMO", "1") == "1"
# One-click sign-in as a seeded demo account (for reviewers). Off unless set.
DEMO_LOGIN = os.environ.get("LL_DEMO_LOGIN", "0") == "1"
ENABLE_FAULT_INJECTION = os.environ.get("LL_ENABLE_FAULT_INJECTION", "1") == "1"
