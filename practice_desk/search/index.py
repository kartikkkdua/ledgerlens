"""Build search units ("chunks") from an extraction result.

Units are small on purpose so a match points at one clause, not a page:
  * prose: one unit per sentence; its context is the whole clause/paragraph
    and its section path (e.g. "13. Schedule C ... > 13.2 Operative requirement")
  * key-value and short lines (invoice boxes): one unit per line; context is
    the box (section) it sits in
  * table rows: one unit per row written as "Header: value; Header: value"
    so a row keeps its column meaning; context is the header plus the rows
    either side
Each unit keeps the page and the boxes of the lines it came from, which is
what a citation highlights.
"""
from __future__ import annotations

import json
import re

SENT_SPLIT = re.compile(r"(?<=[.;!?])\s+(?=[A-Z0-9(\"'])")
KV_LINE = re.compile(r"^[A-Za-z][A-Za-z /#.&()-]{0,40}:\s*\S")


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def build_chunks(result: dict) -> list[dict]:
    chunks: list[dict] = []
    ord_ = 0

    def add(page: int, kind: str, section: str, text: str, context: str, boxes: list, line_ids: list[str]):
        nonlocal ord_
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 2:
            return
        ord_ += 1
        chunks.append({"page": page, "ord": ord_, "kind": kind, "section": section or "", "text": text,
                       "context": re.sub(r"\s+", " ", context).strip()[:2000], "boxes": boxes, "line_ids": line_ids})

    tables_by_page: dict[int, list[dict]] = {}
    for t in result.get("tables", []):
        tables_by_page.setdefault(t["page"], []).append(t)

    for page in result["pages"]:
        pno = page["page"]
        lines = [l for l in page["lines"] if l["kind"] not in ("footer", "table_header", "table_row")]
        # group consecutive lines that share a section into blocks
        blocks: list[list[dict]] = []
        for l in lines:
            if blocks and blocks[-1][-1]["section"] == l["section"] and l["kind"] != "heading" \
                    and blocks[-1][-1]["kind"] != "heading" and blocks[-1][-1]["column"] == l["column"]:
                blocks[-1].append(l)
            else:
                blocks.append([l])
        for b in blocks:
            if b[0]["kind"] == "heading" and len(b) == 1:
                add(pno, "heading", b[0]["section"], b[0]["text"], b[0]["text"], [b[0]["bbox"]], [b[0]["id"]])
                continue
            section = b[0]["section"]
            block_text = " ".join(l["text"] for l in b)
            # short / key-value lines stand alone; wrapped prose is split into sentences
            prose: list[dict] = []

            def flush_prose():
                if not prose:
                    return
                joined = ""
                spans = []  # (start, end, line)
                for l in prose:
                    if joined:
                        joined += " "
                    spans.append((len(joined), len(joined) + len(l["text"]), l))
                    joined += l["text"]
                pos = 0
                for sent in SENT_SPLIT.split(joined):
                    start = joined.find(sent, pos)
                    end = start + len(sent)
                    pos = end
                    covered = [s[2] for s in spans if s[0] < end and s[1] > start]
                    add(pno, "sentence", section, sent, block_text,
                        [l["bbox"] for l in covered], [l["id"] for l in covered])
                prose.clear()

            for l in b:
                is_kv = bool(KV_LINE.match(l["text"])) and len(l["text"]) < 90
                if is_kv or l["kind"] in ("summary", "handwritten") or len(l["text"]) < 40 and not l["text"].endswith(","):
                    flush_prose()
                    kind = "note" if l["kind"] == "handwritten" else "line"
                    add(pno, kind, section, l["text"], block_text, [l["bbox"]], [l["id"]])
                else:
                    prose.append(l)
            flush_prose()

        for t in tables_by_page.get(pno, []):
            hdr = t["header"]
            rows = t["rows"]
            for i, r in enumerate(rows):
                pairs = [f"{h}: {c}" for h, c in zip(hdr, r["cells"]) if c]
                around = [rows[j] for j in (i - 1, i + 1) if 0 <= j < len(rows)]
                ctx = " | ".join(hdr) + " || " + " || ".join(" | ".join(c or "" for c in x["cells"]) for x in around)
                add(pno, "row", f"Table on page {pno}: " + " | ".join(hdr)[:80], "; ".join(pairs), ctx, [r["bbox"]], [])
    return chunks


def insert_chunks(conn, document_id: str, firm_id: str, client_id: str, chunks: list[dict]) -> None:
    conn.executemany(
        """INSERT INTO chunks(document_id, firm_id, client_id, page, ord, kind, section, text, context, boxes_json, line_ids)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        [(document_id, firm_id, client_id, c["page"], c["ord"], c["kind"], c["section"], c["text"], c["context"],
          json.dumps(c["boxes"]), ",".join(c["line_ids"])) for c in chunks],
    )
