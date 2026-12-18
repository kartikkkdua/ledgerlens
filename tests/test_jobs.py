"""Background jobs: status transitions, deduplication, retries, recovery."""
from practice_desk import config, db, worker

from .conftest import fixture_bytes, upload


def events(doc_id):
    return [(e["stage"], e["event"]) for e in db.q("SELECT stage, event FROM job_events WHERE document_id=? ORDER BY id", doc_id)]


def chunk_count(doc_id):
    return db.q1("SELECT COUNT(*) n FROM chunks WHERE document_id=?", doc_id)["n"]


def test_upload_is_acknowledged_before_processing(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    r = upload(owner, lab, "04_OCR_And_Recovery/01_text_invoice.pdf")
    assert r["status"] == "queued" and r["document_id"].startswith("doc_") and not r["duplicate"]
    d = owner.get(f"/api/documents/{r['document_id']}").json()
    assert d["status"] == "queued" and d["stage"] == "extract"
    worker.drain()
    d = owner.get(f"/api/documents/{r['document_id']}").json()
    assert d["status"] == "ready"
    assert events(r["document_id"]) == [
        ("extract", "queued"), ("extract", "running"), ("extract", "done"),
        ("index", "queued"), ("index", "running"), ("index", "done"), (None, "ready")]


def test_same_bytes_twice_is_one_document_and_no_duplicate_hits(world):
    owner, jun = world["owner"], world["ids"]["Juniper"]
    first = world["docs"]["01_steel_tax_invoice.pdf"]
    before = chunk_count(first)
    r = upload(owner, jun, "01_Juniper_Transit/01_steel_tax_invoice.pdf", name="renamed_copy.pdf")
    assert r["duplicate"] is True and r["document_id"] == first
    worker.drain()
    assert chunk_count(first) == before
    assert db.q1("SELECT COUNT(*) n FROM documents WHERE client_id=? AND sha256=(SELECT sha256 FROM documents WHERE id=?)",
                 jun, first)["n"] == 1
    hits = owner.get(f"/api/clients/{jun}/search", params={"q": "Northforge Steelworks GSTIN"}).json()
    texts = [h["text"] for h in hits]
    assert len(texts) == len(set((h["document_id"], h["text"]) for h in hits))


def test_same_filename_different_bytes_is_a_new_document(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    a = owner.post(f"/api/clients/{lab}/documents",
                   files=[("files", ("invoice.png", fixture_bytes("04_OCR_And_Recovery/03_scanned_invoice.png"), "image/png"))]).json()
    b = owner.post(f"/api/clients/{lab}/documents",
                   files=[("files", ("invoice.png", fixture_bytes("04_OCR_And_Recovery/timber_invoice_handwritten_page.png"), "image/png"))]).json()
    assert a["results"][0]["document_id"] != b["results"][0]["document_id"]
    assert not b["results"][0]["duplicate"]
    worker.drain(timeout_s=120)


def test_transient_index_failure_is_retried_then_ready(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    r = upload(owner, lab, "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf", simulate="transient_once:index")
    worker.drain()
    d = owner.get(f"/api/documents/{r['document_id']}").json()
    assert d["status"] == "ready"
    ev = events(r["document_id"])
    assert ("index", "retry_scheduled") in ev and ev[-1] == (None, "ready")
    idx = next(j for j in d["jobs"] if j["stage"] == "index")
    assert idx["attempts"] == 2


def test_partial_write_then_retry_does_not_duplicate(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    clean = upload(owner, world["ids"]["Cedar"], "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf")
    assert clean["duplicate"]  # already indexed in Cedar: gives the clean chunk count
    expected = chunk_count(clean["document_id"])
    r = upload(owner, lab, "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf", simulate="partial_once:index")
    # run exactly the extract job and the failing index attempt
    worker.run_one()
    worker.run_one()
    half = chunk_count(r["document_id"])
    assert 0 < half < expected
    st = owner.get(f"/api/documents/{r['document_id']}").json()["status"]
    assert st == "queued"  # waiting for retry, NOT searchable
    hits = owner.get(f"/api/clients/{lab}/search", params={"q": "logger export missing depot"}).json()
    assert all(h["document_id"] != r["document_id"] for h in hits)
    worker.drain()
    assert chunk_count(r["document_id"]) == expected
    assert owner.get(f"/api/documents/{r['document_id']}").json()["status"] == "ready"


def test_damaged_file_fails_at_extraction_without_blocking_others(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    bad = upload(owner, lab, "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")
    good = upload(owner, lab, "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg")
    worker.drain(timeout_s=120)
    b = owner.get(f"/api/documents/{bad['document_id']}").json()
    g = owner.get(f"/api/documents/{good['document_id']}").json()
    assert (b["status"], b["error_stage"], b["error_code"], b["retryable"]) == ("failed", "extract", "unreadable_file", 0)
    assert g["status"] == "ready"
    assert owner.post(f"/api/documents/{bad['document_id']}/retry").status_code == 409  # not retryable


def test_retry_limit_then_manual_retry(world, monkeypatch):
    owner, lab = world["owner"], world["ids"]["Lab"]
    calls = {"n": 0}
    real = worker.run_index

    def always_fail(job):
        calls["n"] += 1
        raise worker.TransientError("index store unavailable (simulated)")

    monkeypatch.setattr(worker, "run_index", always_fail)
    r = upload(owner, lab, "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf")
    worker.drain()
    d = owner.get(f"/api/documents/{r['document_id']}").json()
    assert calls["n"] == config.MAX_ATTEMPTS
    assert (d["status"], d["error_stage"], d["retryable"]) == ("failed", "index", 1)
    monkeypatch.setattr(worker, "run_index", real)
    assert owner.post(f"/api/documents/{r['document_id']}/retry").status_code == 200
    worker.drain()
    assert owner.get(f"/api/documents/{r['document_id']}").json()["status"] == "ready"


def test_restart_requeues_jobs_left_running(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    r = upload(owner, lab, "04_OCR_And_Recovery/01_text_invoice.pdf", name="other.pdf")
    if r["duplicate"]:
        return
    job = worker.claim("dead-worker")  # claimed, then the process "dies"
    assert job is not None
    with db.tx() as conn:
        conn.execute("UPDATE jobs SET locked_at = locked_at - 10000 WHERE id=?", (job["id"],))
    assert worker.recover_stale() >= 1
    assert db.q1("SELECT status FROM jobs WHERE id=?", job["id"])["status"] == "queued"
    worker.drain()


def test_fair_claiming_prefers_firm_not_recently_served(world):
    """Firm A has a backlog; firm B uploads one file. With one slot per firm,
    B's job is claimed before A's second job."""
    owner, solo = world["owner"], world["solo"]
    a1 = upload(owner, world["ids"]["Lab"], "02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf")
    a2 = upload(owner, world["ids"]["Lab"], "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
    b1 = upload(solo, world["ids"]["Pine"], "01_Juniper_Transit/03_safety_footwear_invoice.pdf")
    j1 = worker.claim("w1")
    j2 = worker.claim("w2")  # the second slot cannot go to the firm already running one
    assert {j1["firm_id"], j2["firm_id"]} == {world["ids"]["firm_a"], world["ids"]["firm_b"]}
    with db.tx() as conn:  # hand them back
        conn.execute("UPDATE jobs SET status='queued', locked_by=NULL WHERE id IN (?,?)", (j1["id"], j2["id"]))
    worker.drain(timeout_s=120)
    for x in (a1, a2, b1):
        assert db.q1("SELECT status FROM documents WHERE id=?", x["document_id"])["status"] == "ready"


def test_rejects_unsupported_and_empty_files(world):
    owner, lab = world["owner"], world["ids"]["Lab"]
    r = owner.post(f"/api/clients/{lab}/documents", files=[("files", ("notes.txt", b"hello", "text/plain")),
                                                          ("files", ("empty.pdf", b"", "application/pdf"))]).json()
    codes = [x.get("code") for x in r["results"]]
    assert codes == ["unsupported_type", "empty_file"]
