"""Who supplied / who manufactured / which GSTIN - answered from extracted
party records, never from free text, so roles are never mixed up.

Roles kept apart:
  seller      the party in the SUPPLIER / BILLED FROM box (issues the bill)
  buyer       BILL TO (normally the client itself)
  consignee   SHIP TO
  manufacturer  a "Manufacturer:" value printed on the bill
  registrant  the legal entity on a GST registration record
A GSTIN is attached to a party only when a document prints it for that party:
the GSTIN in a seller box belongs to the seller; a manufacturer's GSTIN must
come from a registration record of that exact legal (or trade) name. If no
document establishes it, the answer says so.
"""
from __future__ import annotations

import json
import re

from .. import db
from .text import GENERIC_PRODUCT_WORDS, PRODUCT_SYNONYMS, REQUEST_WORDS, STOP, tokens

SUPPLY_RE = re.compile(r"\b(suppl\w*|vendors?|sellers?|sold|sells?|bought|purchas\w*|billed from)\b", re.I)
MANUF_RE = re.compile(r"\b(manufactur\w*|made|maker|produc\w*)\b", re.I)
GST_RE = re.compile(r"\b(gstins?|gst\s*(no|number|registration)|tax registration)\b", re.I)
BUYER_RE = re.compile(r"\b(bill(ed)?\s+to|buyers?|consignee|ship(ped)?\s+to)\b", re.I)
INTENT_WORDS = {"supplied", "supply", "supplies", "supplier", "suppliers", "vendor", "vendors", "seller", "sellers",
                "sold", "sell", "sells", "bought", "purchased", "purchase", "manufactured", "manufacturer",
                "manufacturers", "manufacture", "made", "maker", "produced", "producer", "gstin", "gst", "number",
                "registration", "belongs", "belong", "listed", "bill", "billed", "registrant", "buyer", "consignee",
                "it", "them", "its", "their", "whose", "registered"}


def norm_name(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def wants_facts(q: str) -> bool:
    return bool(SUPPLY_RE.search(q) or MANUF_RE.search(q) or GST_RE.search(q) or BUYER_RE.search(q))


def product_phrases(q: str) -> list[str]:
    phrases: list[str] = []
    for seg in re.split(r"[,?;.!]|\band\b|\bor\b", q.lower()):
        words = [t for t in tokens(seg.replace("'s", "")) if t not in STOP and t not in INTENT_WORDS
                 and t not in REQUEST_WORDS and not t.isdigit() and len(t) >= 3]
        if words:
            p = " ".join(words)
            if p not in phrases:
                phrases.append(p)
    return phrases


def _cite(doc: dict, client_id: str, ev: dict | None, what: str) -> dict | None:
    if not ev:
        return None
    verify = "ocr" in (ev.get("source") or "") and (ev.get("confidence") or 0) < 85
    return {"document_id": doc["id"], "filename": doc["filename"], "doc_type": doc["doc_type"], "page": ev["page"],
            "bbox": ev.get("bbox"), "anchor": ev.get("anchor"), "confidence": ev.get("confidence"),
            "source": ev.get("source"), "what": what, "verify": verify,
            "link": f"#/c/{client_id}/d/{doc['id']}/p/{ev['page']}" + (
                "?hl=" + ",".join(str(x) for x in ev["bbox"]) if ev.get("bbox") else "")}


def answer_facts(firm_id: str, client_id: str, q: str, document_ids: list[str] | None) -> dict | None:
    if not wants_facts(q):
        return None
    docs = {d["id"]: dict(d) for d in db.q(
        "SELECT id, filename, doc_type, title FROM documents WHERE firm_id=? AND client_id=? AND status='ready'",
        firm_id, client_id)}
    if document_ids:
        docs = {k: v for k, v in docs.items() if k in document_ids}
    parties = [dict(p) for p in db.q(
        "SELECT * FROM parties WHERE firm_id=? AND client_id=?", firm_id, client_id) if p["document_id"] in docs]
    for p in parties:
        p["citations"] = json.loads(p["citations_json"])
        p["aliases"] = json.loads(p["aliases_json"] or "[]")
    items = [dict(i) for i in db.q(
        "SELECT document_id, description, amount FROM line_items WHERE firm_id=? AND client_id=?", firm_id, client_id)
        if i["document_id"] in docs]
    bills = [d for d in docs.values() if d["doc_type"] in ("invoice", "credit_note")]
    registrants = [p for p in parties if p["role"] == "registrant"]

    def party(doc_id, role):
        return next((p for p in parties if p["document_id"] == doc_id and p["role"] == role), None)

    phrases = product_phrases(q)
    results = []
    unmatched = []

    def doc_match(phrase: str) -> list[tuple[float, dict]]:
        core = [w for w in phrase.split() if w not in GENERIC_PRODUCT_WORDS] or phrase.split()
        scored = []
        for d in bills:
            descs = [i["description"] or "" for i in items if i["document_id"] == d["id"]]
            seller = party(d["id"], "seller")
            name_text = norm_name((seller or {}).get("name")) + " " + norm_name(d["title"])
            ok_all = True
            share = 1.0
            name_hit = True
            for w in core:
                alts = PRODUCT_SYNONYMS.get(w, {w})
                hits = sum(1 for x in descs if set(tokens(x)) & alts)
                in_name = bool(set(tokens(name_text)) & alts)
                if not hits and not in_name:
                    ok_all = False
                    break
                share = min(share, hits / len(descs) if descs else 0.0)
                name_hit = name_hit and in_name
            if ok_all:
                scored.append((1.0 if name_hit else share, d))
        scored.sort(key=lambda x: -x[0])
        strong = [x for x in scored if x[0] >= 0.5]
        return strong or scored[:1]

    targets: list[tuple[str, list[dict]]] = []
    if phrases:
        for ph in phrases:
            m = doc_match(ph)
            if m:
                targets.append((ph, [d for _, d in m]))
                continue
            # otherwise the phrase may name a party directly ("Arcbeam Rolling Works")
            named = [p for p in parties if p["name"] and len(ph.split()) >= 1
                     and set(ph.split()) <= set(norm_name(p["name"]).split())]
            if named:
                targets.append((ph, [{"_party": p} for p in named]))
            else:
                unmatched.append(ph)
    else:
        targets.append(("all bills", bills))

    for label, ds in targets:
        if ds and "_party" in ds[0]:
            for x in ds:
                p = x["_party"]
                d = docs[p["document_id"]]
                results.append({
                    "subject": label, "kind": "party",
                    "rows": [{"role": p["role"], "name": p["name"], "gstin": p["gstin"],
                              "gstin_valid": p["gstin_valid"],
                              "citations": [c for c in (_cite(d, client_id, p["citations"].get("name"), f"{p['role']} name"),
                                                        _cite(d, client_id, p["citations"].get("gstin"), f"{p['role']} GSTIN")) if c]}],
                    "notes": [],
                })
            continue
        # merge bills from the same seller (invoice + credit note)
        by_seller: dict[str, list[dict]] = {}
        for d in ds:
            s = party(d["id"], "seller")
            by_seller.setdefault(norm_name((s or {}).get("name")) or d["id"], []).append(d)
        for _, group in by_seller.items():
            group.sort(key=lambda d: 0 if d["doc_type"] == "invoice" else 1)
            main = group[0]
            seller = party(main["id"], "seller")
            manu = party(main["id"], "manufacturer")
            buyer = party(main["id"], "buyer")
            rows, notes = [], []
            if seller:
                rows.append({"role": "seller (supplier / billed from)", "name": seller["name"], "gstin": seller["gstin"],
                             "gstin_valid": seller["gstin_valid"],
                             "citations": [c for c in (
                                 _cite(main, client_id, seller["citations"].get("name"), "supplier's bill: seller name"),
                                 _cite(main, client_id, seller["citations"].get("gstin"), "supplier's bill: seller GSTIN")) if c]})
                if seller["gstin"] and not seller["gstin_valid"]:
                    notes.append(f"The GSTIN printed for {seller['name']} ('{seller['gstin']}') is not in valid GSTIN format.")
            else:
                notes.append("No seller box found on this bill.")
            if buyer:
                rows.append({"role": "bill-to (buyer)", "name": buyer["name"], "gstin": buyer["gstin"],
                             "gstin_valid": buyer["gstin_valid"],
                             "citations": [c for c in (_cite(main, client_id, buyer["citations"].get("name"), "bill-to name"),) if c]})
            if manu:
                m_row = {"role": "manufacturer", "name": manu["name"], "gstin": None, "gstin_valid": None,
                         "citations": [c for c in (_cite(main, client_id, manu["citations"].get("name"),
                                                         "manufacturer named on the bill"),) if c]}
                reg = next((r for r in registrants if norm_name(r["name"]) == norm_name(manu["name"])
                            or norm_name(manu["name"]) in {norm_name(a) for a in r["aliases"]}), None)
                if reg:
                    rd = docs[reg["document_id"]]
                    m_row["gstin"], m_row["gstin_valid"] = reg["gstin"], reg["gstin_valid"]
                    m_row["citations"] += [c for c in (
                        _cite(rd, client_id, reg["citations"].get("name"), "manufacturer's registration: legal name"),
                        _cite(rd, client_id, reg["citations"].get("gstin"), "manufacturer's registration: GSTIN")) if c]
                    rows.append({"role": "GST registrant", "name": reg["name"], "gstin": reg["gstin"],
                                 "gstin_valid": reg["gstin_valid"],
                                 "citations": [c for c in (_cite(rd, client_id, reg["citations"].get("gstin"),
                                                                 "registration record"),) if c]})
                    if seller and seller["gstin"] and seller["gstin"] != reg["gstin"]:
                        notes.append(f"{seller['gstin']} on the bill belongs to the seller {seller['name']}, "
                                     f"not to the manufacturer {manu['name']}.")
                elif seller and norm_name(seller["name"]) == norm_name(manu["name"]):
                    # same legal name, but no document prints a GSTIN *for the manufacturer*: say so, don't attach
                    notes.append(f"The manufacturer named on the bill, {manu['name']}, has the same legal name as the "
                                 f"seller. The bill prints GSTIN {seller['gstin'] or '(none)'} for the seller; no "
                                 f"document prints a GSTIN for the manufacturer itself.")
                else:
                    notes.append(f"Manufacturer {manu['name']} is a different entity from the seller. Its GSTIN is "
                                 f"not found in the indexed documents (no registration record for that name); "
                                 f"the seller's GSTIN is not reused for it.")
                rows.append(m_row)
                # keep manufacturer right after seller for readability
                rows.sort(key=lambda r: {"seller (supplier / billed from)": 0, "manufacturer": 1,
                                         "GST registrant": 2, "bill-to (buyer)": 3}.get(r["role"], 9))
            else:
                notes.append("The bill does not name a manufacturer.")
            also = [{"document_id": d["id"], "filename": d["filename"], "doc_type": d["doc_type"]} for d in group[1:]]
            results.append({"subject": label, "kind": "bill", "document": {
                "document_id": main["id"], "filename": main["filename"], "doc_type": main["doc_type"],
                "title": main["title"]}, "related_documents": also, "rows": rows, "notes": notes})

    return {"phrases": phrases, "results": results, "unmatched": unmatched}
