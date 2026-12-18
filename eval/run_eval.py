"""Repeatable evaluation: extraction, retrieval, recovery, tenancy.

Default: starts the app in this process on a free port with a fresh, empty
data directory, seeds the demo firms (background workers ON, exactly like
production), and runs every check over HTTP with a separate session per user.

    python eval/run_eval.py                      # fresh local instance
    python eval/run_eval.py --base-url https://<demo-host> --password <demo password>

Writes eval/out/results.md and eval/out/results.json.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
from make_samples import unfamiliar_invoice  # noqa: E402

FIX = ROOT / "fixtures"
RESULTS: list[dict] = []
DEADLINE_Q = "What is the claim deadline for a delayed temperature-controlled shipment?"
STEEL_Q = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"


def record(cid, area, inp, expected, observed, ok, note=""):
    RESULTS.append({"id": cid, "area": area, "input": inp, "expected": expected, "observed": observed,
                    "result": "PASS" if ok else "FAIL", "note": note})
    print(f"[{'PASS' if ok else 'FAIL'}] {cid} {area}: {observed}")


def check(cid, area, inp, expected):
    """Decorator: run the check, record exceptions as failures."""
    def wrap(fn):
        try:
            observed, ok, note = fn()
        except Exception as e:  # noqa: BLE001
            observed, ok, note = f"error: {type(e).__name__}: {e}", False, "check raised"
        record(cid, area, inp, expected, observed, ok, note)
        return fn
    return wrap


# ------------------------------------------------------------------ setup --
def start_local(password: str) -> str:
    data = tempfile.mkdtemp(prefix="ll-eval-")
    os.environ.update({"LL_DATA_DIR": data, "LL_DB_PATH": f"{data}/eval.db", "LL_FILES_DIR": f"{data}/files",
                       "LL_DEMO_PASSWORD": password, "LL_SEED_DEMO": "1", "LL_RETRY_BASE_S": "0.5"})
    import uvicorn
    from ledgerlens.api import app
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/healthz").status_code == 200:
                return base
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError("server did not start")


class User:
    def __init__(self, base, email, password):
        self.c = httpx.Client(base_url=base, timeout=60)
        r = self.c.post("/api/auth/login", json={"email": email, "password": password})
        r.raise_for_status()
        self.me = self.c.get("/api/me").json()
        self.email = email

    def client_id(self, name):
        return next(c["id"] for c in self.me["clients"] if c["name"] == name)

    def docs(self, cid):
        return self.c.get(f"/api/clients/{cid}/documents").json()

    def doc(self, cid, filename):
        return next(d for d in self.docs(cid) if d["filename"] == filename)

    def ask(self, cid, q, **kw):
        r = self.c.post(f"/api/clients/{cid}/chat", json={"question": q, **kw})
        r.raise_for_status()
        return r.json()

    def upload(self, cid, name, data, simulate=None):
        r = self.c.post(f"/api/clients/{cid}/documents", files=[("files", (name, data, "application/octet-stream"))],
                        data={"simulate": simulate} if simulate else {})
        r.raise_for_status()
        return r.json()["results"][0]

    def wait(self, doc_id, statuses=("ready", "failed"), timeout=240):
        end = time.time() + timeout
        while time.time() < end:
            d = self.c.get(f"/api/documents/{doc_id}").json()
            if d["status"] in statuses:
                return d
            time.sleep(0.5)
        return d

    def extraction(self, doc_id):
        return self.c.get(f"/api/documents/{doc_id}/extraction").json()


def wait_all_ready(u: User, cid: str, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        ds = u.docs(cid)
        if ds and all(d["status"] in ("ready", "failed") for d in ds):
            return ds
        time.sleep(1)
    return u.docs(cid)


# ------------------------------------------------------------------ checks --
def run(base: str, password: str) -> None:
    owner = User(base, "owner@abacuslane.example", password)
    maya = User(base, "maya@abacuslane.example", password)
    dev = User(base, "dev@abacuslane.example", password)
    solo = User(base, "solo@brightwater.example", password)
    jun, mer, ced, lab = (owner.client_id(n) for n in ("Juniper Transit", "Meridian Venue Works", "Cedar Fulfilment",
                                                         "OCR & Recovery Lab"))
    pine = solo.client_id("Pine Studio")
    t0 = time.time()
    for cid in (jun, mer, ced, lab):
        wait_all_ready(owner, cid)
    wait_all_ready(solo, pine)
    print(f"seeded documents processed in {time.time() - t0:.1f}s")

    # ---------------------------------------------------------- extraction
    @check("E1", "extraction", "Juniper / 01_text_invoice.pdf (selectable text)",
           "JT-2026-014, Northbay Supplies, INR, 3 rows, subtotal 11,590 + handling 300 = 11,890 all reconciled")
    def _():
        x = owner.extraction(owner.doc(jun, "01_text_invoice.pdf")["id"])["invoice"]
        rows = [(i["description"], i["quantity"], i["unit_price"], i["amount"]) for i in x["line_items"]]
        ok = (x["number"] == "JT-2026-014" and x["vendor"] == "Northbay Supplies" and x["currency"] == "INR"
              and len(rows) == 3 and all(c["status"] == "ok" for c in x["reconciliation"]["checks"]))
        return f"{x['number']}, {x['vendor']}, {x['currency']}, rows={rows}, checks={[c['status'] for c in x['reconciliation']['checks']]}", ok, ""

    @check("E2", "extraction", "Pine Studio (firm B) / 03_scanned_invoice.png (scan)",
           "QP-2026-031; rows 2,160 + 600 + 480 = 3,240; printed total 3,250 kept; mismatch of 10.00 reported; pen note flagged")
    def _():
        e = solo.extraction(solo.doc(pine, "03_scanned_invoice.png")["id"])
        x = e["invoice"]
        c = next(c for c in x["reconciliation"]["checks"] if c["check"] == "total")
        notes = [w["text_read"] for w in e["warnings"] if w["code"] == "handwritten_note"]
        ok = (x["number"] == "QP-2026-031" and [i["amount"] for i in x["line_items"]] == [2160, 600, 480]
              and c["status"] == "mismatch" and c["printed"] == 3250 and abs(c["difference"] - 10) < 0.01 and notes)
        return f"{x['number']}, amounts={[i['amount'] for i in x['line_items']]}, computed={c['computed']}, printed={c['printed']}, status={c['status']}, handwritten notes read={notes}", ok, ""

    @check("E3", "extraction", "Juniper / 02_timber_handwritten_scan.pdf (2-page scan, pen notes)",
           "24 rows; rows = net 232,036; net + IGST 41,766.48 = 273,802.48 vs printed 273,877.48 -> 75.00 mismatch reported; pen notes flagged; seller GSTIN 05DEMOX0205T1ZX")
    def _():
        e = owner.extraction(owner.doc(jun, "02_timber_handwritten_scan.pdf")["id"])
        x = e["invoice"]
        c = {c["check"]: c for c in x["reconciliation"]["checks"]}
        seller = next(p for p in e["parties"] if p["role"] == "seller")
        hand = sum(1 for w in e["warnings"] if w["code"] == "handwritten_note")
        ok = (len(x["line_items"]) == 24 and c["rows vs subtotal"]["status"] == "ok"
              and abs(c["total"]["difference"] - 75) < 0.01 and seller["gstin"] == "05DEMOX0205T1ZX" and hand > 0)
        return (f"rows={len(x['line_items'])}, rows vs subtotal={c['rows vs subtotal']['status']}, total difference="
                f"{c['total']['difference']:.2f}, seller GSTIN={seller['gstin']} (OCR read {seller.get('gstin_raw')}), "
                f"handwritten notes flagged={hand}"), ok, "GSTIN on page 1 is misread by OCR; the cleanly read copy on page 2 is used and flagged for review"

    @check("E4", "extraction", "Meridian / 04_GST_sectionwise_invoice_register.pdf (7 pages)",
           "173 rows, header columns kept per row, B2B / AMEND / B2C sections present")
    def _():
        e = owner.extraction(owner.doc(mer, "04_GST_sectionwise_invoice_register.pdf")["id"])
        rows = [r for t in e["tables"] for r in t["rows"]]
        secs = sorted({r["cells"][1] for r in rows})
        first = dict(zip(e["tables"][0]["header"], rows[0]["cells"]))
        return f"rows={len(rows)}, sections={secs}, first row={first}", len(rows) == 173 and {"B2B", "AMEND", "B2C"} <= set(secs), ""

    @check("E5", "extraction", "Lab / timber_invoice_handwritten_rotated.jpg (photo turned 90°)",
           "page turned upright; 16 rows; page subtotal 139,876 reconciles")
    def _():
        e = owner.extraction(owner.doc(lab, "timber_invoice_handwritten_rotated.jpg")["id"])
        x = e["invoice"]
        c = x["reconciliation"]["checks"]
        return (f"rotation={e['pages'][0]['rotation']}, rows={len(x['line_items'])}, checks={[(k['check'], k['status']) for k in c]}",
                e["pages"][0]["rotation"] in (90, 270) and len(x["line_items"]) == 16 and all(k["status"] == "ok" for k in c), "")

    sample, meta = unfamiliar_invoice()

    @check("E6", "extraction", f"Generated invoice {meta['number']}.pdf: unfamiliar layout (From:/Bill to:, Item|Qty|Rate|Line Total, USD, one blank quantity)",
           "vendor, number, date, USD, 3 rows, blank quantity -> null (not 0), VAT and total reconcile")
    def _():
        up = owner.upload(lab, f"{meta['number']}.pdf", sample)
        owner.wait(up["document_id"])
        x = owner.extraction(up["document_id"])["invoice"]
        q = [i["quantity"] for i in x["line_items"]]
        ok = (x["vendor"] == "Harbour Office Supplies Ltd" and x["number"] == meta["number"] and x["currency"] == "USD"
              and q == [4, None, 3] and all(c["status"] == "ok" for c in x["reconciliation"]["checks"]))
        return f"vendor={x['vendor']}, number={x['number']}, currency={x['currency']}, quantities={q}, checks={[c['status'] for c in x['reconciliation']['checks']]}", ok, ""

    # ----------------------------------------------------------- retrieval
    @check("R1", "retrieval", f"Cedar: '{DEADLINE_Q}'",
           "agreement p.13 §13.2 (14 calendar days) ranked first, cited with page + box; p.1 30-day rule shown as a conflicting clause with the override wording")
    def _():
        r = maya.ask(ced, DEADLINE_Q, use_cache=False)
        top = r["evidence"][0]
        conf = r["conflicts"] or {}
        ok = (top["page"] == 13 and "within 14 calendar days" in top["text"] and "13.2" in top["section"]
              and any(p["page"] == 1 for p in conf.get("passages", [])) and any("overrides" in s for s in conf.get("precedence_statements", [])))
        return f"top: p.{top['page']} [{top['section']}] \"{top['text'][:90]}…\"; conflicts: {conf.get('summary')}", ok, ""

    @check("R2", "retrieval", "Cedar follow-up: 'Does the service notice state a different deadline, or does the agreement supply it?'",
           "notice passage says it does not state the deadline; agreement passage gives 14 days")
    def _():
        first = maya.ask(ced, DEADLINE_Q)
        r = maya.ask(ced, "Does the service notice state a different deadline, or does the agreement supply it?",
                     session_id=first["session_id"])
        by = {b["document_type"]: b["passage"] for b in r["by_document"] if b["passage"]}
        n = by.get("notice", {})
        ok = "within 14" in by.get("agreement", {}).get("text", "") and "does not change or state" in (n.get("text", "") + n.get("context", ""))
        return f"agreement: \"{by.get('agreement', {}).get('text', '')[:80]}…\" | notice p.{n.get('page')}: contains 'does not change or state the filing deadline' = {'does not change or state' in (n.get('text', '') + n.get('context', ''))}", ok, ""

    @check("R3", "retrieval", "Cedar: 'What interest rate applies to late payment of invoices?'",
           "Not found in the indexed documents; no evidence returned")
    def _():
        r = maya.ask(ced, "What interest rate applies to late payment of invoices?", use_cache=False)
        return f"status={r['answer']['status']}, text=\"{r['answer']['text'][:60]}\", why={r.get('closest_miss', {}).get('why_not_used')}", r["answer"]["status"] == "not_found" and not r["evidence"], ""

    @check("R4", "retrieval + tenancy", f"'{STEEL_Q}' asked by Maya in Juniper and by Dev in Meridian (separate sessions)",
           "Juniper: seller = manufacturer = Northforge Steelworks. Meridian: seller Rivetlane (GSTIN 05DEMOX0071R1ZX), manufacturer Arcbeam with GSTIN 05DEMOX0105A1ZX cited from the registration record")
    def _():
        j = {r["role"]: r for r in maya.ask(jun, STEEL_Q)["facts"]["results"][0]["rows"]}
        m = {r["role"]: r for r in dev.ask(mer, STEEL_Q)["facts"]["results"][0]["rows"]}
        S, M = "seller (supplier / billed from)", "manufacturer"
        reg_cited = any(c["filename"] == "03_manufacturer_registration_scan.pdf" for c in m[M]["citations"])
        ok = (j[S]["name"] == j[M]["name"] == "Northforge Steelworks" and m[S]["name"] == "Rivetlane Metals Distribution"
              and m[S]["gstin"] == "05DEMOX0071R1ZX" and m[M]["name"] == "Arcbeam Rolling Works"
              and m[M]["gstin"] == "05DEMOX0105A1ZX" and reg_cited)
        return (f"Juniper: seller {j[S]['name']} / manufacturer {j[M]['name']}; Meridian: seller {m[S]['name']} ({m[S]['gstin']}) / "
                f"manufacturer {m[M]['name']} ({m[M]['gstin']}, registration cited={reg_cited})"), ok, "the documents differ: Juniper bought from the mill itself, Meridian from a distributor"

    # --------------------------------------------------------------- cache
    @check("C1", "reuse (cache)", "same Juniper question twice, then a new Juniper document becomes ready, then the question again",
           "1st miss, 2nd hit (same key, same generation), after the new document: miss with a higher generation and the new document in the evidence")
    def _():
        q = "Who supplied the paper rolls?"
        a = owner.ask(jun, q)
        b = owner.ask(jun, q)
        data, meta2 = unfamiliar_invoice(first_item="Thermal paper rolls box")
        up = owner.upload(jun, "paper_rolls_invoice.pdf", data)
        owner.wait(up["document_id"])
        c = owner.ask(jun, q)
        new_doc = any(res.get("document", {}).get("document_id") == up["document_id"] for res in (c.get("facts") or {}).get("results", []))
        ok = (a["cache"]["status"] == "miss" and b["cache"]["status"] == "hit" and a["cache"]["key"] == b["cache"]["key"]
              and c["cache"]["status"] == "miss" and c["cache"]["generation"] > b["cache"]["generation"] and new_doc)
        owner.c.delete(f"/api/documents/{up['document_id']}")
        return (f"1st={a['cache']['status']} gen {a['cache']['generation']}, 2nd={b['cache']['status']} ({b['timing_ms']} ms vs {a['timing_ms']} ms), "
                f"after new doc={c['cache']['status']} gen {c['cache']['generation']}, new doc cited={new_doc}"), ok, "generation bump on 'ready' makes every older key miss"

    # ------------------------------------------------------------ recovery
    @check("P1", "recovery", "Lab: fresh generated invoice uploaded with simulate=transient_once:index",
           "index attempt 1 fails, retry scheduled with backoff, attempt 2 succeeds, document Ready, no duplicate search units")
    def _():
        data, m3 = unfamiliar_invoice()
        up = owner.upload(lab, f"{m3['number']}.pdf", data, simulate="transient_once:index")
        d = owner.wait(up["document_id"])
        ev = [e["event"] for e in d["events"] if e["stage"] == "index"]
        idx = next(j for j in d["jobs"] if j["stage"] == "index")
        return f"status={d['status']}, index events={ev}, index attempts={idx['attempts']}", d["status"] == "ready" and "retry_scheduled" in ev and idx["attempts"] == 2, ""

    @check("P2", "recovery", "Lab: fresh invoice with simulate=partial_once:index (half the search units committed, then a crash)",
           "document stays not-searchable while partial; retry replaces the partial rows; final unit count equals a clean run")
    def _():
        seed = int(time.time())
        data, m4 = unfamiliar_invoice(seed=seed)
        clean = owner.upload(lab, f"clean-{m4['number']}.pdf", data)
        owner.wait(clean["document_id"])
        data2, m5 = unfamiliar_invoice(seed=seed + 1)  # same layout and rows, different invoice number
        up = owner.upload(lab, f"partial-{m5['number']}.pdf", data2, simulate="partial_once:index")
        d = owner.wait(up["document_id"])
        ev = [(e["stage"], e["event"], e["detail"]) for e in d["events"]]
        crash = next((x[2] for x in ev if x[1] == "retry_scheduled"), "")
        done = [x[2] for x in ev if x[0] == "index" and x[1] == "done"]
        clean_done = [e["detail"] for e in owner.c.get(f"/api/documents/{clean['document_id']}").json()["events"]
                      if e["stage"] == "index" and e["event"] == "done"]
        ok = d["status"] == "ready" and "simulated crash" in crash and done == clean_done
        return f"status={d['status']}, crash='{crash[:80]}', final={done}, clean run={clean_done}", ok, ""

    @check("P3", "recovery", "Lab: corrupted_invoice_expected_failure.pdf (59-byte truncated PDF), seeded alongside good files",
           "Failed at extract with unreadable_file, not retryable (manual retry refused); the other Lab files are Ready")
    def _():
        d = owner.doc(lab, "corrupted_invoice_expected_failure.pdf")
        r = owner.c.post(f"/api/documents/{d['id']}/retry")
        others = [x["status"] for x in owner.docs(lab) if x["filename"].startswith("timber")]
        ok = d["status"] == "failed" and d["error_stage"] == "extract" and d["error_code"] == "unreadable_file" and r.status_code == 409 and set(others) == {"ready"}
        return f"{d['status']} at {d['error_stage']} ({d['error_code']}: {d['error_message']}), manual retry -> HTTP {r.status_code}, other files: {others}", ok, ""

    @check("P4", "dedup", "Juniper: 01_steel_tax_invoice.pdf uploaded again under another name",
           "duplicate=true, same document id, no new job, search hit count unchanged")
    def _():
        before = owner.c.get(f"/api/clients/{jun}/search", params={"q": "Northforge Steelworks"}).json()
        orig = owner.doc(jun, "01_steel_tax_invoice.pdf")
        up = owner.upload(jun, "copy_of_steel.pdf", (FIX / "01_Juniper_Transit/01_steel_tax_invoice.pdf").read_bytes())
        time.sleep(1)
        after = owner.c.get(f"/api/clients/{jun}/search", params={"q": "Northforge Steelworks"}).json()
        n = len(owner.docs(jun))
        ok = up["duplicate"] and up["document_id"] == orig["id"] and len(before) == len(after) and not any(d["filename"] == "copy_of_steel.pdf" for d in owner.docs(jun))
        return f"duplicate={up['duplicate']}, same id={up['document_id'] == orig['id']}, hits before/after={len(before)}/{len(after)}, documents in Juniper={n}", ok, ""

    @check("P5", "concurrency", "Meridian: upload the rotated timber photo; while it processes ask Meridian (and firm B asks Pine Studio)",
           "questions answered from ready documents during processing, with the processing file listed as not yet searchable; after Ready the timber supplier is found")
    def _():
        q = "Who supplied our timber?"
        before = dev.ask(mer, q, use_cache=False)
        up = owner.upload(mer, "timber_photo.jpg", (FIX / "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg").read_bytes())
        during = dev.ask(mer, STEEL_Q, use_cache=False)
        other_firm = solo.ask(pine, "What is the printed total on invoice QP-2026-031?", use_cache=False)
        d = owner.c.get(f"/api/documents/{up['document_id']}").json()
        state_during = d["status"]
        owner.wait(up["document_id"])
        after = dev.ask(mer, q, use_cache=False)
        sellers = [row["name"] for res in (after.get("facts") or {}).get("results", []) for row in res["rows"] if row["role"].startswith("seller")]
        pending = during["index_status"].get("not_yet_searchable", [])
        ok = (before["answer"]["status"] == "not_found" and during["answer"]["status"] == "answered"
              and other_firm["answer"]["status"] == "answered" and "Cedarline Timber Company" in sellers)
        owner.c.delete(f"/api/documents/{up['document_id']}")
        return (f"before: {before['answer']['status']}; during (doc {state_during}, pending={pending}): steel answered in "
                f"{during['timing_ms']} ms, firm B answered={other_firm['answer']['status']}; after Ready: sellers={sellers}"), ok, "pending list depends on timing; the photo may already be Ready on a fast machine"

    # --------------------------------------------------------------- access
    @check("A1", "access", "Juniper document link opened by Dev (same firm, not assigned) and by Sam (other firm)",
           "Dev -> 403 on documents/extraction/page image/chat; Sam -> 404 (existence not revealed)")
    def _():
        doc = owner.doc(jun, "01_steel_tax_invoice.pdf")["id"]
        paths = [f"/api/documents/{doc}", f"/api/documents/{doc}/extraction", f"/api/documents/{doc}/pages/1/image",
                 f"/api/clients/{jun}/documents"]
        d = [dev.c.get(p).status_code for p in paths] + [dev.c.post(f"/api/clients/{jun}/chat", json={"question": "steel"}).status_code]
        s = [solo.c.get(p).status_code for p in paths] + [solo.c.post(f"/api/clients/{jun}/chat", json={"question": "steel"}).status_code]
        return f"Dev: {d}; Sam: {s}", set(d) == {403} and set(s) == {404}, ""

    @check("A2", "access", "client user juniper.user@client.example",
           "sees only Juniper Transit; Cedar -> 403; cannot create clients")
    def _():
        cu = User(base, "juniper.user@client.example", password)
        names = [c["name"] for c in cu.me["clients"]]
        r1 = cu.c.get(f"/api/clients/{ced}/documents").status_code
        r2 = cu.c.post("/api/clients", json={"name": "x"}).status_code
        return f"clients={names}, Cedar -> {r1}, create client -> {r2}", names == ["Juniper Transit"] and r1 == 403 and r2 == 403, ""


def write_report(base: str) -> None:
    out = ROOT / "eval" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(RESULTS, indent=2))
    passed = sum(r["result"] == "PASS" for r in RESULTS)
    lines = [f"# Evaluation results", "", f"Target: `{base}` · {time.strftime('%Y-%m-%d %H:%M:%S')} · "
             f"**{passed}/{len(RESULTS)} passed**", "",
             "| ID | Area | Input | Expected | Observed | Result | Note |", "|---|---|---|---|---|---|---|"]
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    for r in RESULTS:
        lines.append(f"| {r['id']} | {r['area']} | {esc(r['input'])} | {esc(r['expected'])} | {esc(r['observed'])} | "
                     f"{r['result']} | {esc(r['note'])} |")
    (out / "results.md").write_text("\n".join(lines) + "\n")
    print(f"\n{passed}/{len(RESULTS)} passed -> {out / 'results.md'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--password", default=os.environ.get("LL_DEMO_PASSWORD", "eval-demo-password"))
    a = ap.parse_args()
    base = a.base_url or start_local(a.password)
    run(base, a.password)
    write_report(base)
    sys.exit(0 if all(r["result"] == "PASS" for r in RESULTS) else 1)
