"""Retrieval, citations, honest no-answer, conflicts and the answer cache."""
from fastapi.testclient import TestClient

from practice_desk import worker
from practice_desk.api import app

from .conftest import login, upload

DEADLINE_Q = "What is the claim deadline for a delayed temperature-controlled shipment?"
STEEL_Q = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"


def ask(c, client_id, q, **kw):
    r = c.post(f"/api/clients/{client_id}/chat", json={"question": q, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_buried_clause_beats_early_similar_clause(world):
    r = ask(world["owner"], world["ids"]["Cedar"], DEADLINE_Q, use_cache=False)
    assert r["answer"]["status"] == "answered"
    top = r["evidence"][0]
    assert top["page"] == 13 and "within 14 calendar days" in top["text"]
    assert top["section"].endswith("13.2 Operative requirement")
    assert top["link"].startswith(f"#/c/{world['ids']['Cedar']}/d/") and "/p/13?hl=" in top["link"]
    assert "13.1 Applicability" not in top["context"] or len(top["context"]) < 2000  # clause, not the whole agreement
    # the page-1 30-day rule is surfaced as a conflict, with the override wording
    c = r["conflicts"]
    assert any(p["page"] == 1 and "30 calendar days" in p["text"] for p in c["passages"])
    assert any("overrides" in s for s in c["precedence_statements"])


def test_follow_up_quotes_notice_and_agreement(world):
    owner = world["owner"]
    first = ask(owner, world["ids"]["Cedar"], DEADLINE_Q)
    r = ask(owner, world["ids"]["Cedar"], "Does the service notice state a different deadline, or does the agreement supply it?",
            session_id=first["session_id"])
    assert r["query"]["carried_from_previous_question"]
    by = {b["document_type"]: b for b in r["by_document"]}
    assert "within 14 calendar days" in by["agreement"]["passage"]["text"]
    notice_text = by["notice"]["passage"]["text"] + " " + by["notice"]["passage"]["context"]
    assert "does not change or state the filing deadline" in notice_text


def test_unanswerable_question_is_not_answered(world):
    for q in ("What interest rate applies to late payment of invoices?", "What is the insurance premium for shipment TC-7713?"):
        r = ask(world["owner"], world["ids"]["Cedar"], q, use_cache=False)
        assert r["answer"]["status"] == "not_found", q
        assert r["answer"]["text"].startswith("Not found in the indexed documents")
        assert r["evidence"] == []


def test_steel_question_differs_between_juniper_and_meridian(world):
    maya = login(TestClient(app), "maya@a.example")  # Juniper
    dev = login(TestClient(app), "dev@a.example")    # Meridian
    j = ask(maya, world["ids"]["Juniper"], STEEL_Q)
    m = ask(dev, world["ids"]["Meridian"], STEEL_Q)
    jr = {row["role"]: row for row in j["facts"]["results"][0]["rows"]}
    mr = {row["role"]: row for row in m["facts"]["results"][0]["rows"]}
    assert jr["seller (supplier / billed from)"]["name"] == "Northforge Steelworks"
    assert jr["manufacturer"]["name"] == "Northforge Steelworks"
    assert jr["manufacturer"]["gstin"] is None  # only the seller's GSTIN is printed; not borrowed
    assert mr["seller (supplier / billed from)"]["name"] == "Rivetlane Metals Distribution"
    assert mr["seller (supplier / billed from)"]["gstin"] == "05DEMOX0071R1ZX"
    assert mr["manufacturer"]["name"] == "Arcbeam Rolling Works"
    assert mr["manufacturer"]["gstin"] == "05DEMOX0105A1ZX"  # from the registration, not the bill
    docs = {c["filename"] for c in mr["manufacturer"]["citations"]}
    assert docs == {"01_steel_distributor_invoice.pdf", "03_manufacturer_registration_scan.pdf"}
    # the seller's GSTIN is never attached to the manufacturer
    assert mr["manufacturer"]["gstin"] != mr["seller (supplier / billed from)"]["gstin"]


def test_juniper_products_and_unestablished_manufacturer_gstin(world):
    r = ask(world["owner"], world["ids"]["Juniper"],
            "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?")
    by = {x["subject"]: {row["role"]: row for row in x["rows"]} for x in r["facts"]["results"]}
    assert by["timber"]["seller (supplier / billed from)"]["name"] == "Cedarline Timber Company"
    assert by["timber"]["seller (supplier / billed from)"]["gstin"] == "05DEMOX0205T1ZX"
    shoes = by["safety shoes"]
    assert shoes["seller (supplier / billed from)"]["name"] == "Dockstep Industrial Footwear"
    assert shoes["manufacturer"]["name"] == "Lockstep Footwear Works"
    assert shoes["manufacturer"]["gstin"] is None  # not established by any document


def test_repeat_query_is_served_from_cache_and_invalidated_by_new_document(world):
    owner, cedar = world["owner"], world["ids"]["Cedar"]
    q = "What does the receiving log say about the temperature loggers?"
    a = ask(owner, cedar, q)
    b = ask(owner, cedar, q)
    assert b["cache"]["status"] == "hit" and b["cache"]["key"] == a["cache"]["key"]
    assert b["answer"] == a["answer"]
    gen = a["cache"]["generation"]
    # while the new file is processing the cache still answers (index unchanged) and says what is excluded
    up = upload(owner, cedar, "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf")
    c = ask(owner, cedar, q)
    assert c["cache"]["status"] == "hit"
    assert "03_mixed_packet_handwritten_receiving_log.pdf" in c["index_status"]["not_yet_searchable"]
    worker.drain(timeout_s=120)
    d = ask(owner, cedar, q)
    assert d["cache"]["status"] == "miss" and d["cache"]["generation"] > gen
    assert any(e["document_id"] == up["document_id"] for e in d["evidence"])  # new doc is now searchable


def test_cache_scope_and_filter_change_the_key(world):
    owner = world["owner"]
    q = "Who supplied our steel?"
    j = ask(owner, world["ids"]["Juniper"], q)
    m = ask(owner, world["ids"]["Meridian"], q)
    assert j["cache"]["key"] != m["cache"]["key"]
    f = ask(owner, world["ids"]["Juniper"], q, document_id=world["docs"]["01_steel_tax_invoice.pdf"])
    assert f["cache"]["key"] != j["cache"]["key"]


def test_single_document_scope(world):
    r = ask(world["owner"], world["ids"]["Cedar"], DEADLINE_Q,
            document_id=world["docs"]["01_cold_chain_service_notice.pdf"], use_cache=False)
    assert all(e["filename"] == "01_cold_chain_service_notice.pdf" for e in r["evidence"])
