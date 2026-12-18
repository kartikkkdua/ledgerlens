"""Clause-level retrieval: SQLite FTS5 (BM25) for recall, then a re-rank that
asks "how much of the question does this one sentence/row cover?".

Why a re-rank: BM25 alone happily ranks the 24 copies of "They are not
deadline rules." above the one clause that states a deadline, because the
word is rare in each sentence. Coverage weights every question concept by
its rarity in this client's index, so a clause that matches *temperature*,
*controlled*, *delayed* and *remedy request* beats one that matches only
*deadline*.
Only chunks of documents with status 'ready' in the caller's firm + client
are ever read.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field

from .. import db
from .text import DOC_NAME_PREFIX, DOC_VERBS, REQUEST_WORDS, STOP, SYNONYMS, stem, stems, tokens

DOC_TYPE_WORDS = {"notice": "notice", "agreement": "agreement", "contract": "agreement", "invoice": "invoice",
                  "registration": "registration"}


@dataclass
class Group:
    term: str
    alts: set[str]  # stems that count as a match
    raw: set[str] = field(default_factory=set)  # words sent to FTS (it applies its own stemmer)
    weight: float = 1.0
    carried: bool = False  # from the previous question in this chat
    doc_word: bool = False  # names a kind of document ("notice"); weak evidence of topic
    df: int = 0  # how many retrieved units contain it


@dataclass
class Hit:
    chunk_id: int
    document_id: str
    filename: str
    doc_type: str
    page: int
    kind: str
    section: str
    text: str
    context: str
    boxes: list
    bm25: float
    coverage: float = 0.0
    matched: list[str] = field(default_factory=list)
    score: float = 0.0
    duplicates: list[int] = field(default_factory=list)  # pages with the same text


def concept_groups(question: str, carried: str | None = None) -> tuple[list[Group], set[str]]:
    groups: list[Group] = []
    doc_types: set[str] = set()
    seen = set()

    def add_from(text: str, is_carried: bool):
        toks = tokens(text)
        mentions_doc = any(t in DOC_TYPE_WORDS for t in toks) or "credit note" in text.lower()
        for i, t in enumerate(toks):
            if "-" in t and all(p in seen for p in t.split("-")):
                continue
            if t in STOP or len(t) < 2 or t in seen:
                continue
            nxt = toks[i + 1] if i + 1 < len(toks) else ""
            if nxt in DOC_TYPE_WORDS and t in DOC_NAME_PREFIX:
                continue  # "service" in "service notice"
            if t in REQUEST_WORDS or (mentions_doc and t in DOC_VERBS):
                continue
            is_doc_word = t in DOC_TYPE_WORDS or (t in ("credit", "note") and "credit note" in text.lower())
            if is_doc_word and not is_carried and t in DOC_TYPE_WORDS:
                doc_types.add(DOC_TYPE_WORDS[t])
            if t == "credit" and nxt == "note" and not is_carried:
                doc_types.add("credit_note")
            seen.add(t)
            alts = {stem(t)}
            raw = {t}
            for s in SYNONYMS.get(t, ()):
                alts |= {stem(x) for x in s.split()}
                raw |= set(s.split())
            groups.append(Group(t, alts, raw=raw, carried=is_carried, doc_word=is_doc_word))

    add_from(question, False)
    if carried:
        add_from(carried, True)
    return groups, doc_types


def _fts_query(groups: list[Group]) -> str:
    terms = set()
    for g in groups:
        for a in g.raw:
            for part in re.split(r"[^a-z0-9]+", a.lower()):
                if part and part not in STOP:
                    terms.add(part)
    return " OR ".join(f'"{t}"' for t in sorted(terms))


def retrieve(firm_id: str, client_id: str, groups: list[Group], document_ids: list[str] | None = None,
             limit: int = 300, doc_types: set[str] | None = None) -> list[Hit]:
    if not groups:
        return []
    match = _fts_query(groups)
    if not match:
        return []
    params: list = [match, firm_id, client_id]
    doc_filter = ""
    if document_ids:
        doc_filter = f" AND c.document_id IN ({','.join('?' * len(document_ids))})"
        params.extend(document_ids)
    rows = db.q(
        f"""SELECT c.id, c.document_id, d.filename, d.doc_type, c.page, c.kind, c.section, c.text, c.context,
                   c.boxes_json, bm25(chunks_fts, 1.0, 0.3) AS bm
            FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN documents d ON d.id = c.document_id
            WHERE chunks_fts MATCH ? AND c.firm_id = ? AND c.client_id = ? AND d.status = 'ready'{doc_filter}
            ORDER BY bm LIMIT {int(limit)}""",
        *params,
    )
    total = db.q1(
        "SELECT COUNT(*) AS n FROM chunks c JOIN documents d ON d.id=c.document_id "
        "WHERE c.firm_id=? AND c.client_id=? AND d.status='ready'", firm_id, client_id)["n"] or 1
    hits = [Hit(r["id"], r["document_id"], r["filename"], r["doc_type"] or "other", r["page"], r["kind"],
                r["section"] or "", r["text"], r["context"] or "", json.loads(r["boxes_json"] or "[]"),
                -r["bm"]) for r in rows]
    if not hits:
        return []

    # concept weights: rarer in this client's index -> more important
    hit_stems = [(stems(h.text), stems(h.section)) for h in hits]
    for g in groups:
        g.df = sum(1 for ts, _ in hit_stems if ts & g.alts)
        g.weight = math.log(1 + total / (1 + g.df)) * (0.5 if g.carried or g.doc_word else 1.0)
    wsum = sum(g.weight for g in groups) or 1.0
    max_bm = max(h.bm25 for h in hits) or 1.0

    qtoks = [stem(t) for t in tokens(" ".join(g.term for g in groups if not g.carried))]
    for h, (ts, ss) in zip(hits, hit_stems):
        got = 0.0
        for g in groups:
            if ts & g.alts:
                got += g.weight
                h.matched.append(g.term)
            elif ss & g.alts:
                got += 0.5 * g.weight  # matched only in the section heading
                h.matched.append(g.term + "(section)")
        h.coverage = got / wsum
        seq = [stem(t) for t in tokens(h.text)]
        phrase = sum(1 for a, b in zip(qtoks, qtoks[1:]) if any(x == a and y == b for x, y in zip(seq, seq[1:])))
        kind_adj = 0.0 if h.kind in ("sentence", "line", "row", "note") else -0.05
        # the question names a kind of document ("the credit note"): prefer it
        type_adj = 0.1 if doc_types and h.doc_type in doc_types else 0.0
        h.score = 0.7 * h.coverage + 0.3 * (h.bm25 / max_bm) + 0.05 * min(phrase, 3) + kind_adj + type_adj

    hits.sort(key=lambda h: h.score, reverse=True)
    # collapse identical boilerplate (control copies, repeated disclaimers)
    seen: dict[tuple[str, str], Hit] = {}
    out: list[Hit] = []
    for h in hits:
        key = (h.document_id, re.sub(r"\W+", " ", h.text.lower()).strip())
        if key in seen:
            seen[key].duplicates.append(h.page)
            continue
        seen[key] = h
        out.append(h)
    return out


def specific_groups(groups: list[Group]) -> list[Group]:
    """The question's most distinctive terms (rarest in this index). Carried
    follow-up terms count, since the follow-up is about the same subject."""
    cand = [g for g in groups if not g.doc_word]
    ws = sorted((g.weight for g in cand), reverse=True)
    if not ws:
        return []
    cut = ws[0] * 0.6
    return [g for g in cand if g.weight >= cut]


def unknown_terms(groups: list[Group]) -> list[str]:
    """Question terms that occur nowhere in the client's ready documents."""
    return [g.term for g in groups if not g.carried and not g.doc_word and g.df == 0]
