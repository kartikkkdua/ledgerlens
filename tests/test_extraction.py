"""Extraction output: structure, nulls vs zeros, totals reconciliation, OCR flags."""
import pytest

from practice_desk.extract.pipeline import extract, sniff
from practice_desk.extract.sources import Unreadable

from .conftest import fixture_bytes


def run(rel):
    data = fixture_bytes(rel)
    return extract(data, sniff(data))[0]


def check(inv, name):
    return next(c for c in inv["reconciliation"]["checks"] if c["check"] == name)


def test_text_invoice_rows_totals_and_charges():
    r = run("04_OCR_And_Recovery/01_text_invoice.pdf")
    inv = r["invoice"]
    assert inv["number"] == "JT-2026-014" and inv["date"] == "2026-12-02" and inv["currency"] == "INR"
    assert inv["vendor"] == "Northbay Supplies"
    assert [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in inv["line_items"]] == [
        ("Dock labels", 3.0, 1240.0, 3720.0), ("Cable trays", 7.0, 850.0, 5950.0), ("Safety tags", 6.0, 320.0, 1920.0)]
    # handling is a charge outside the rows, not a mismatch
    assert inv["totals"]["charges"][0]["value"] == 300.0
    assert all(c["status"] == "ok" for c in inv["reconciliation"]["checks"])
    # every field points back to the page
    for f in r["fields"]:
        assert f["page"] == 1 and f["bbox"] and f["anchor"]


def test_multipage_invoice_keeps_rows_in_order_and_cites_pages():
    inv = run("01_Juniper_Transit/01_steel_tax_invoice.pdf")["invoice"]
    assert len(inv["line_items"]) == 30
    assert [i["sku"] for i in inv["line_items"][:2]] == ["NST-001", "NST-002"]
    assert {i["page"] for i in inv["line_items"]} == {1, 2}
    assert check(inv, "rows vs subtotal")["status"] == "ok"
    assert check(inv, "total")["status"] == "ok"  # 95,260 + IGST 17,146.80 = 112,406.80


def test_scanned_invoice_reports_printed_total_mismatch():
    r = run("04_OCR_And_Recovery/03_scanned_invoice.png")
    inv = r["invoice"]
    assert inv["number"] == "QP-2026-031"
    assert [i["amount"] for i in inv["line_items"]] == [2160.0, 600.0, 480.0]
    c = check(inv, "total")
    assert (c["computed"], c["printed"], c["status"]) == (3240.0, 3250.0, "mismatch")
    assert inv["totals"]["total"]["value"] == 3250.0  # printed value kept, not corrected
    codes = {w["code"] for w in r["warnings"]}
    assert "total_mismatch" in codes and "handwritten_note" in codes


def test_timber_scan_tax_line_discrepancy_and_gstin_from_repeat_copy():
    r = run("01_Juniper_Transit/02_timber_handwritten_scan.pdf")
    inv = r["invoice"]
    assert len(inv["line_items"]) == 24
    assert check(inv, "rows vs subtotal")["status"] == "ok"
    c = check(inv, "total")
    assert c["status"] == "mismatch" and round(c["difference"], 2) == 75.0
    seller = next(p for p in r["parties"] if p["role"] == "seller")
    assert seller["gstin"] == "05DEMOX0205T1ZX" and seller["gstin_format_valid"]
    assert any(w["code"] in ("ocr_value_from_repeat", "ocr_value_normalised") for w in r["warnings"])
    assert any(w["code"] == "handwritten_note" for w in r["warnings"])


def test_missing_values_are_null_not_zero():
    r = run("04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
    items = r["invoice"]["line_items"]
    unreadable = [i for i in items if i["quantity"] is None]
    for i in unreadable:
        assert "quantity" in i["missing"]
        assert i["quantity"] is None and i["quantity"] != 0
    assert all(i["quantity"] is None or i["quantity"] > 0 for i in items)
    assert "date" in {f["name"] for f in r["fields"]}


def test_rotated_photo_is_turned_upright():
    r = run("04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg")
    assert r["pages"][0]["rotation"] in (90, 270)
    assert len(r["invoice"]["line_items"]) == 16


def test_register_keeps_all_173_rows_with_headers():
    r = run("02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf")
    rows = [row for t in r["tables"] for row in t["rows"]]
    assert len(rows) == 173
    assert r["tables"][0]["header"][:4] == ["#", "Section", "Period", "Counterparty"]
    first = rows[0]["cells"]
    assert first[0] == "1" and first[1] == "B2B" and first[3] == "Mallowleaf Events" and first[-1] == "1,366.44"
    sections = {row["cells"][1] for row in rows}
    assert {"B2B", "AMEND", "B2C"} <= sections


def test_registration_scan_parties_alias_and_pen_note():
    r = run("02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf")
    reg = next(p for p in r["parties"] if p["role"] == "registrant")
    assert reg["name"] == "Arcbeam Rolling Works" and "Arcbeam Industrial Steel" in reg["aliases"]
    assert reg["gstin"] == "05DEMOX0105A1ZX"
    notes = [(w["text_read"].lower(), w["severity"]) for w in r["warnings"] if w["code"] == "handwritten_note"]
    assert any("manufacturer" in t and "seller" in t and sev == "review" for t, sev in notes), notes


def test_pen_note_over_printed_text_is_read_from_the_ink():
    r = run("04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
    notes = [(w["text_read"].lower(), w["confidence"]) for w in r["warnings"] if w["code"] == "handwritten_note"]
    assert any("recheck freight" in t and "hold" in t and "review" in t for t, _ in notes), notes


def test_handwritten_register_keeps_its_rows():
    r = run("03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf")
    assert [p["method"] for p in r["pages"]] == ["text_layer", "ocr"]
    rows = [row for t in r["tables"] if t["page"] == 2 for row in t["rows"]]
    assert len(rows) == 14
    assert any(w["code"] == "handwritten_table" for w in r["warnings"])


def test_agreement_sections_have_clause_paths():
    r = run("03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
    assert r["page_count"] == 24
    p13 = r["pages"][12]["lines"]
    clause = next(l for l in p13 if "within 14" in l["text"])
    assert clause["section"].startswith("13. Schedule C") and clause["section"].endswith("13.2 Operative requirement")


def test_damaged_pdf_is_rejected_as_unreadable():
    with pytest.raises(Unreadable):
        run("04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf")


def test_type_is_sniffed_from_bytes():
    assert sniff(b"%PDF-1.7 ...") == "application/pdf"
    assert sniff(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff(b"\xff\xd8\xff\xe0....") == "image/jpeg"
    assert sniff(b"PK\x03\x04 zip") is None
