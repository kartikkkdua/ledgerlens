"""Question -> evidence-backed answer, with a firm/client-scoped answer cache.

Answers are extractive: every sentence shown to the user is either a quoted
passage from a ready document or a value from an extracted party record,
each with a document + page citation. Nothing is generated, so nothing can be
invented; when the evidence does not cover the question the answer is
"Not found in the indexed documents".

Cache (the reused piece of work on the search path)
  key   = sha256(firm, client, normalised question, document filter,
                 carried follow-up context, client index_generation,
                 RETRIEVER_VERSION, ANSWER_VERSION)
  scope = the key starts from firm + client, and the row also stores them;
          a lookup can only ever see its own client's entries
  limits= CACHE_TTL_S lifetime, CACHE_MAX_PER_CLIENT rows per client
  invalidation: a document becoming ready (or being deleted) bumps the
          client's index_generation, so every older key misses; old-generation
          rows are purged on the next write. Changing the filter or the
          retriever/answer version changes the key.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

from .. import config, db
from .facts import answer_facts
from .retrieve import concept_groups, retrieve, specific_groups, unknown_terms

ANSWER_VERSION = "extractive-v4"
ANSWER_MIN_COVERAGE = 0.55
FOLLOWUP_RE = re.compile(r"\b(it|that|this|those|these|same|different|instead|there|also)\b", re.I)
DURATION_RE = re.compile(r"\b(\d{1,3})[- ](?:(calendar|business|working)[- ])?days?\b", re.I)
PRECEDENCE_RE = re.compile(
    r"(overrides?|supersedes?|prevails?|notwithstanding|takes precedence|applies to [a-z ]+ only|"
    r"does not (?:itself )?(?:change|amend|state)|not (?:itself )?a remedy request|is not (?:an )?amendment)", re.I)

DOC_TYPE_LABEL = {"notice": "service notice", "agreement": "agreement", "invoice": "invoice",
                  "credit_note": "credit note", "registration": "registration record", "register": "register",
                  "receipt_log": "receiving log"}


def normalise(q: str) -> str:
    return re.sub(r"\s+", " ", q.strip().lower())


def carried_context(prev_question: str | None, question: str) -> str | None:
    """Follow-ups ("does the notice state a different deadline?") inherit the
    previous question's terms, at half weight. Only ever called with the
    previous question of the same chat session, which is bound to one client."""
    if not prev_question:
        return None
    if FOLLOWUP_RE.search(question) or len(question.split()) <= 6:
        return prev_question
    return None


def _link(client_id: str, doc_id: str, page: int, boxes: list | None) -> str:
    hl = ""
    if boxes:
        b = [min(x[0] for x in boxes), min(x[1] for x in boxes), max(x[2] for x in boxes), max(x[3] for x in boxes)]
        hl = "?hl=" + ",".join(f"{v:.4f}" for v in b)
    return f"#/c/{client_id}/d/{doc_id}/p/{page}{hl}"


def _ev(client_id: str, h) -> dict:
    return {"document_id": h.document_id, "filename": h.filename, "doc_type": h.doc_type, "page": h.page,
            "section": h.section, "text": h.text, "context": h.context, "boxes": h.boxes, "kind": h.kind,
            "score": round(h.score, 3), "coverage": round(h.coverage, 3), "matched": h.matched,
            "also_on_pages": sorted(set(h.duplicates)), "link": _link(client_id, h.document_id, h.page, h.boxes)}


def index_status(firm_id: str, client_id: str) -> dict:
    rows = db.q("SELECT status, filename FROM documents WHERE firm_id=? AND client_id=?", firm_id, client_id)
    st = {"ready": 0, "queued": 0, "processing": 0, "failed": 0}
    pending = []
    for r in rows:
        st[r["status"]] = st.get(r["status"], 0) + 1
        if r["status"] in ("queued", "processing"):
            pending.append(r["filename"])
    st["not_yet_searchable"] = pending
    if pending:
        st["note"] = (f"{len(pending)} document(s) are still processing and are not included in this answer: "
                      + ", ".join(pending[:5]))
    return st


def _compose(firm_id: str, client_id: str, question: str, document_id: str | None, carried: str | None) -> dict:
    groups, doc_types = concept_groups(question, carried)
    doc_ids = [document_id] if document_id else None
    facts = answer_facts(firm_id, client_id, question, doc_ids)
    hits = retrieve(firm_id, client_id, groups, doc_ids, doc_types=doc_types)
    spec = specific_groups(groups)
    top = hits[0] if hits else None
    unknown = unknown_terms(groups) if hits else [g.term for g in groups if not g.carried]
    # a term the documents never mention is a strong sign the subject is absent
    blocked = bool(unknown) and (len(unknown) >= 2 or (top is not None and top.coverage < 0.75))
    answerable = bool(top and not blocked and top.coverage >= ANSWER_MIN_COVERAGE
                      and any(g.term in top.matched for g in spec))

    out: dict = {
        "question": question,
        "query": {"terms": [g.term for g in groups if not g.carried],
                  "carried_from_previous_question": [g.term for g in groups if g.carried],
                  "document_types_mentioned": sorted(doc_types),
                  "specific_terms": [g.term for g in spec],
                  "document_filter": document_id},
        "facts": None, "evidence": [], "by_document": [], "conflicts": None,
    }

    lines: list[str] = []
    basis = "passages"
    if facts and facts["results"]:
        basis = "facts"
        out["facts"] = facts
        for r in facts["results"]:
            if r["kind"] == "party":
                row = r["rows"][0]
                lines.append(f"{row['name']} ({row['role']}): GSTIN {row['gstin'] or 'not printed'}.")
                continue
            d = r["document"]
            head = f"“{r['subject']}”: {DOC_TYPE_LABEL.get(d['doc_type'], d['doc_type'])} {d['filename']}"
            if r["related_documents"]:
                head += " (also " + ", ".join(x["filename"] for x in r["related_documents"]) + ")"
            lines.append(head)
            for row in r["rows"]:
                g = f", GSTIN {row['gstin']}" if row["gstin"] else (", GSTIN not established" if row["role"] == "manufacturer" else "")
                if row["gstin"] and any(c.get("verify") and "GSTIN" in c["what"] for c in row["citations"]):
                    g += " (read by OCR with low confidence: verify on the page)"
                lines.append(f"  • {row['role']}: {row['name']}{g}")
            for n in r["notes"]:
                lines.append(f"  ↳ {n}")
        for ph in facts["unmatched"]:
            lines.append(f"“{ph}”: Not found in the indexed documents (no bill in this client workspace covers it).")
        if answerable:
            out["evidence"] = [_ev(client_id, h) for h in hits[:3]]
    elif answerable:
        out["evidence"] = [_ev(client_id, h) for h in hits[:6]]
        lines.append(f"From {top.filename}, page {top.page}"
                     + (f", {top.section.split(' > ')[-1]}" if top.section else "") + f": “{top.text}”")
    else:
        lines.append("Not found in the indexed documents.")
        if top:
            missing = [g.term for g in spec if g.term not in top.matched]
            why = f"covers {top.coverage:.0%} of the question; missing: {', '.join(missing) or 'too little overlap'}"
            if blocked:
                why = f"the indexed documents never mention: {', '.join(unknown)}"
            out["closest_miss"] = {**_ev(client_id, top), "why_not_used": why}

    # one best passage from each document type the question names
    ready_types = {r["doc_type"] for r in db.q(
        "SELECT DISTINCT doc_type FROM documents WHERE firm_id=? AND client_id=? AND status='ready'", firm_id, client_id)}
    shown_types = [dt for dt in sorted(doc_types) if dt in ready_types or len(doc_types) >= 2]
    # quote each named document only when the question compares them or follows up
    compares = bool(carried) or bool(re.search(r"\b(or|different|differ|same|both|compare|versus|vs)\b", question, re.I))
    if shown_types and hits and basis == "passages":
        for dt in shown_types:
            best = next((h for h in hits if h.doc_type == dt and h.coverage >= 0.3), None)
            label = DOC_TYPE_LABEL.get(dt, dt)
            if best:
                ctx_sentences = [s for s in re.split(r"(?<=[.])\s+", best.context) if PRECEDENCE_RE.search(s)]
                out["by_document"].append({"document_type": dt, "label": label, "passage": _ev(client_id, best),
                                           "precedence_statements": ctx_sentences[:2]})
                if basis == "passages" and answerable and best.chunk_id != top.chunk_id and compares:
                    lines.append(f"The {label} ({best.filename}, page {best.page}): “{best.text}”")
                    for s in ctx_sentences[:1]:
                        if s.strip() != best.text.strip():
                            lines.append(f"  ↳ same clause: “{s.strip()}”")
            else:
                out["by_document"].append({"document_type": dt, "label": label, "passage": None,
                                           "note": f"No ready {label} in this workspace addresses this."})

    # different periods for the same question: show them all and why one applies
    if answerable and basis == "passages":
        primary_dur = {m.group(0).lower() for m in DURATION_RE.finditer(top.text)}
        related = []
        for h in hits[1:15]:
            if h.coverage < 0.4 * top.coverage or (h.document_id == top.document_id and h.text == top.text):
                continue
            durs = {m.group(0).lower() for m in DURATION_RE.finditer(h.text)}
            if primary_dur and durs and durs != primary_dur:
                related.append(h)
        if related:
            prec = [s.strip() for s in re.split(r"(?<=[.])\s+", top.context) if PRECEDENCE_RE.search(s)]
            for h in related:
                prec += [s.strip() for s in re.split(r"(?<=[.])\s+", h.context) if PRECEDENCE_RE.search(s)
                         and s.strip() not in prec]
            out["conflicts"] = {
                "summary": f"The indexed documents state more than one period: "
                           + "; ".join(sorted(primary_dur)) + f" ({top.filename} p.{top.page}) vs "
                           + "; ".join(f"{', '.join(sorted({m.group(0).lower() for m in DURATION_RE.finditer(h.text)}))} "
                                       f"({h.filename} p.{h.page})" for h in related[:3]) + ".",
                "why_it_matters": "Using the wrong clause changes the deadline. The clause quoted first matches "
                                  "every condition in the question; the others are shown so you can check the "
                                  "precedence wording yourself.",
                "precedence_statements": prec[:4],
                "passages": [_ev(client_id, h) for h in related[:3]],
            }
            lines.append("Note: other clauses state a different period — " + out["conflicts"]["summary"])
            for s in prec[:2]:
                lines.append(f"  ↳ precedence wording: “{s}”")

    status = "answered" if (basis == "facts" or answerable) else "not_found"
    if basis == "facts" and facts and facts["unmatched"] and len(facts["unmatched"]) == len(facts["phrases"]):
        status = "not_found"
    out["answer"] = {"status": status, "basis": basis, "text": "\n".join(lines)}
    return out


def ask(firm_id: str, client_id: str, question: str, document_id: str | None = None,
        prev_question: str | None = None, use_cache: bool = True) -> dict:
    t0 = time.perf_counter()
    carried = carried_context(prev_question, question)
    gen = db.q1("SELECT index_generation FROM clients WHERE id=? AND firm_id=?", client_id, firm_id)["index_generation"]
    key = hashlib.sha256(json.dumps([firm_id, client_id, normalise(question), document_id or "",
                                     normalise(carried or ""), gen, config.RETRIEVER_VERSION, ANSWER_VERSION]
                                    ).encode()).hexdigest()
    cache = {"key": key[:16], "generation": gen, "scope": "firm+client"}
    resp = None
    if use_cache:
        row = db.q1("SELECT * FROM query_cache WHERE key=? AND firm_id=? AND client_id=? AND created_at > ?",
                    key, firm_id, client_id, db.now() - config.CACHE_TTL_S)
        if row:
            resp = json.loads(row["response_json"])
            db.connect().execute("UPDATE query_cache SET hits=hits+1, last_hit_at=? WHERE key=?", (db.now(), key))
            cache.update(status="hit", age_s=round(db.now() - row["created_at"], 1), hits=row["hits"] + 1)
    if resp is None:
        resp = _compose(firm_id, client_id, question, document_id, carried)
        cache["status"] = "miss" if use_cache else "bypass"
        if use_cache:
            with db.tx() as conn:
                conn.execute("DELETE FROM query_cache WHERE firm_id=? AND client_id=? AND generation < ?",
                             (firm_id, client_id, gen))
                conn.execute("""INSERT OR REPLACE INTO query_cache(key, firm_id, client_id, generation, created_at, hits,
                                response_json) VALUES (?,?,?,?,?,0,?)""",
                             (key, firm_id, client_id, gen, db.now(), json.dumps(resp)))
                conn.execute("""DELETE FROM query_cache WHERE key IN (
                                  SELECT key FROM query_cache WHERE firm_id=? AND client_id=?
                                  ORDER BY COALESCE(last_hit_at, created_at) DESC LIMIT -1 OFFSET ?)""",
                             (firm_id, client_id, config.CACHE_MAX_PER_CLIENT))
    ms = (time.perf_counter() - t0) * 1000
    resp["cache"] = cache
    resp["index_status"] = index_status(firm_id, client_id)  # always fresh, never cached
    resp["timing_ms"] = round(ms, 1)
    db.connect().execute("INSERT INTO query_log(firm_id, client_id, cache, ms, at) VALUES (?,?,?,?,?)",
                         (firm_id, client_id, cache["status"], ms, db.now()))
    return resp
