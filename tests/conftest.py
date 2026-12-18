"""Test setup: a fresh data directory per test session, no background
threads (jobs are run inline with worker.drain), no automatic seeding.

Environment variables must be set before practice_desk.config is imported."""
import os
import shutil
import tempfile
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="pd-test-")
os.environ.update({
    "PD_DATA_DIR": _TMP,
    "PD_DB_PATH": str(Path(_TMP) / "test.db"),
    "PD_FILES_DIR": str(Path(_TMP) / "files"),
    "PD_SEED_DEMO": "0",
    "PD_NO_WORKER": "1",
    "PD_RETRY_BASE_S": "0.05",
    "PD_ENABLE_FAULT_INJECTION": "1",
})

from fastapi.testclient import TestClient  # noqa: E402

from practice_desk import db, worker  # noqa: E402
from practice_desk.api import app  # noqa: E402

FIX = Path(__file__).resolve().parent.parent / "fixtures"
PASSWORD = "test-password-1"


def fixture_bytes(rel: str) -> bytes:
    return (FIX / rel).read_bytes()


@pytest.fixture(scope="session", autouse=True)
def _cleanup():
    yield
    shutil.rmtree(_TMP, ignore_errors=True)


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


def login(client, email: str) -> TestClient:
    """A separate TestClient (own cookie jar) per user = a separate session."""
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return c


def upload(c: TestClient, client_id: str, rel: str, simulate: str | None = None, name: str | None = None):
    files = [("files", (name or Path(rel).name, fixture_bytes(rel), "application/octet-stream"))]
    data = {"simulate": simulate} if simulate else {}
    r = c.post(f"/api/clients/{client_id}/documents", files=files, data=data)
    assert r.status_code == 202, r.text
    return r.json()["results"][0]


@pytest.fixture(scope="session")
def world(client):
    """Two firms; firm A with Juniper, Meridian, Cedar, Lab; accountants with
    different assignments; a client user; firm B solo practice."""
    db.init()
    owner = TestClient(app)
    r = owner.post("/api/auth/signup", json={"email": "owner@a.example", "password": PASSWORD,
                                             "name": "Owner A", "firm_name": "Firm A"})
    assert r.status_code == 200
    ids = {"firm_a": r.json()["firm_id"]}
    for name in ("Juniper", "Meridian", "Cedar", "Lab"):
        ids[name] = owner.post("/api/clients", json={"name": name}).json()["id"]
    m1 = owner.post("/api/firm/members", json={"email": "maya@a.example", "name": "Maya", "role": "accountant",
                                               "temporary_password": PASSWORD}).json()
    m2 = owner.post("/api/firm/members", json={"email": "dev@a.example", "name": "Dev", "role": "accountant",
                                               "temporary_password": PASSWORD}).json()
    owner.post("/api/firm/members", json={"email": "cu@a.example", "name": "Client user", "role": "client",
                                          "client_id": ids["Juniper"], "temporary_password": PASSWORD})
    for cl in ("Juniper", "Cedar", "Lab"):
        assert owner.post(f"/api/clients/{ids[cl]}/assignments", json={"user_id": m1["user_id"]}).status_code == 200
    owner.post(f"/api/clients/{ids['Meridian']}/assignments", json={"user_id": m2["user_id"]})

    solo = TestClient(app)
    r = solo.post("/api/auth/signup", json={"email": "solo@b.example", "password": PASSWORD,
                                            "name": "Solo", "firm_name": "Firm B"})
    ids["firm_b"] = r.json()["firm_id"]
    ids["Pine"] = solo.post("/api/clients", json={"name": "Pine Studio"}).json()["id"]

    docs = {}
    for cl, rels in {
        "Juniper": ["01_Juniper_Transit/01_steel_tax_invoice.pdf", "01_Juniper_Transit/02_timber_handwritten_scan.pdf",
                    "01_Juniper_Transit/03_safety_footwear_invoice.pdf", "04_OCR_And_Recovery/01_text_invoice.pdf"],
        "Meridian": ["02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
                     "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
                     "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf",
                     "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf"],
        "Cedar": ["03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf",
                  "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf"],
    }.items():
        for rel in rels:
            docs[Path(rel).name] = upload(owner, ids[cl], rel)["document_id"]
    docs["03_scanned_invoice.png"] = upload(solo, ids["Pine"], "04_OCR_And_Recovery/03_scanned_invoice.png")["document_id"]
    worker.drain(timeout_s=300)
    return {"ids": ids, "docs": docs, "owner": owner, "solo": solo}
