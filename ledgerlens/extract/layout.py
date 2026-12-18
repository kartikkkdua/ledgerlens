"""Words -> lines -> cells -> reading order, for text-layer and OCR pages alike.

One layout pass serves clean text, dense tables and scans because all three
arrive here as words with boxes. What differs is only where the words came
from (sources.py) and how much we trust them (confidence, used in flags).

Reading order rules
  * lines are grouped by vertical overlap (text layer) or taken from the OCR
    engine's own line grouping (it copes with slight skew better than we can)
  * a line is split into cells at wide horizontal gaps
  * side-by-side boxes (e.g. SUPPLIER | REFERENCE) are detected as a run of
    lines sharing one gutter; the run is emitted left column first, then right
  * table rows are never split into columns: a row stays one line whose cells
    keep the header's column order
"""
from __future__ import annotations

import re
import statistics

from .model import Line, PageWords, Word

HEADER_TERMS = {
    "sku", "item", "code", "description", "particulars", "goods", "hsn", "sac",
    "qty", "quantity", "uom", "unit", "rate", "price", "gst", "tax", "amount",
    "taxable", "total", "value", "discount", "section", "period", "counterparty",
    "gstin", "document", "date", "gross", "#", "seq", "time", "event", "record",
    "status", "decision", "remarks", "evidence", "id", "owner", "handling",
    "control", "classification", "premises", "location", "activity", "source",
}
DESC_TERMS = {"description", "particulars", "goods", "item", "event", "record", "evidence", "counterparty"}
NUM_TERMS = {"amount", "taxable", "total", "value", "qty", "quantity", "gross", "price", "rate"}

HEADING_RE = re.compile(r"^(\d{1,2}\.(\d{1,2})?|\d{1,2}\.\d{1,2}(\.\d{1,2})?)\s+[A-Z][A-Za-z]")
MONEY_RE = re.compile(r"-?\(?\d[\d,]*\.\d{2}\)?")
FOOTER_RE = re.compile(r"page\s+\d+\s+of\s+\d+", re.I)
SUMMARY_RE = re.compile(
    r"^(page\s+)?(sub\s*-?total|total|grand total|net taxable|amount due|amount payable|balance due|"
    r"tax and settlement|summary|igst|cgst|sgst|gst\b|tax\b|vat\b|handling|freight|shipping|discount|round|printed total|records \d)",
    re.I,
)


def group_lines(pw: PageWords) -> list[Line]:
    if pw.ocr_lines is not None and pw.method == "ocr":
        lines = [Line(words=list(ws)) for ws in pw.ocr_lines if ws]
        return _split_merged(lines)
    words = sorted(pw.words, key=lambda w: (w.yc, w.x0))
    lines: list[list[Word]] = []
    for w in words:
        placed = False
        # compare against the last few lines (words arrive in y order)
        for ln in reversed(lines[-3:]):
            ly0 = min(x.y0 for x in ln)
            ly1 = max(x.y1 for x in ln)
            overlap = min(ly1, w.y1) - max(ly0, w.y0)
            if overlap >= 0.5 * min(w.h, ly1 - ly0):
                ln.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])
    out = [Line(words=sorted(ln, key=lambda w: w.x0)) for ln in lines]
    out.sort(key=lambda l: (round(l.yc, 1), l.x0))
    return out


def _split_merged(lines: list[Line]) -> list[Line]:
    """A pen note written across a printed line comes back from OCR as one
    line. Split it so the note is its own (handwritten) line."""
    out: list[Line] = []
    for ln in lines:
        ws = sorted(ln.words, key=lambda w: w.x0)
        punct = [not any(ch.isalnum() for ch in w.text) for w in ws]
        # punctuation between two ink words belongs to the note ("Recheck freight - hold")
        ink_idx = [i for i, w in enumerate(ws) if w.ink]
        if ink_idx:
            for i in range(ink_idx[0], ink_idx[-1] + 1):
                if punct[i]:
                    ws[i].ink = ws[i].ink or "color"
        ink = [w for w in ws if w.ink]
        printed = [w for w in ws if not w.ink]
        flags = [bool(w.ink) for w in ws]
        # one contiguous run of ink on a mostly printed line = a note over print;
        # interleaved ink and print is a handwritten line some words of which
        # were not recognised as ink, and stays whole
        runs = sum(1 for a, b in zip([False] + flags, flags) if b and not a)
        if ink and len(printed) >= 3 and len(ink) < len(printed) and runs == 1:
            out.append(Line(words=printed))
            out.append(Line(words=ink))
        else:
            out.append(ln)
    return out


def is_handwritten(line: Line) -> bool:
    return bool(line.words) and sum(1 for w in line.words if w.ink) / len(line.words) > 0.5


def split_cells(line: Line) -> list[list[Word]]:
    ws = line.words
    if not ws:
        return []
    h = line.h or 10
    cells = [[ws[0]]]
    for prev, w in zip(ws, ws[1:]):
        gap = w.x0 - prev.x1
        if gap > 1.1 * h:
            cells.append([w])
        else:
            cells[-1].append(w)
    return cells


def _norm(s: str) -> str:
    return re.sub(r"[^a-z#%]+", " ", s.lower()).strip()


def is_table_header(line: Line) -> bool:
    if len(line.cells) < 3:
        return False
    toks: list[str] = []
    for c in line.cells:
        toks.extend(_norm(" ".join(w.text for w in c)).split())
    if not toks:
        return False
    hits = sum(1 for t in toks if t in HEADER_TERMS)
    has_numbers = sum(1 for c in line.cells if re.search(r"\d", " ".join(w.text for w in c)))
    return hits >= 3 and hits / len(toks) >= 0.5 and has_numbers <= 1


def _is_heading(line: Line, page_width: float) -> bool:
    t = line.text.strip()
    if FOOTER_RE.search(t):
        return False
    if HEADING_RE.match(t) and len(t) < 90 and not t.endswith("."):
        return True
    letters = [c for c in t if c.isalpha()]
    if len(letters) >= 4 and len(t) < 60 and sum(c.isupper() for c in letters) / len(letters) > 0.85:
        return True
    return False


def order_page(pw: PageWords) -> list[Line]:
    """Return lines in reading order with cells, kinds, columns and sections."""
    lines = group_lines(pw)
    for ln in lines:
        ln.cells = split_cells(ln)

    # --- tables: header + rows below it share the header's columns ---------
    in_table = False
    header: Line | None = None
    pitch = 0.0
    for i, ln in enumerate(lines):
        if is_table_header(ln):
            ln.kind = "table_header"
            in_table, header, pitch = True, ln, 0.0
            continue
        if in_table and header is not None:
            prev = lines[i - 1]
            gap = ln.y0 - prev.y1
            row_like = len(ln.cells) >= 2 and ln.x1 > header.x0 and ln.x0 < header.x1
            if SUMMARY_RE.match(ln.text.strip()):
                ln.kind = "summary"
                in_table = False
                continue
            allowed = max(3.0 * max(ln.h, 1), 1.8 * pitch)
            if row_like and gap < allowed:
                ln.kind = "table_row"
                pitch = max(pitch, gap) if pitch == 0.0 else pitch
                continue
            # a stray fragment between two rows (OCR noise) does not end the table
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            if (len(ln.cells) == 1 and len(ln.text) < 15 and nxt is not None and len(split_cells(nxt)) >= 3
                    and nxt.y0 - ln.y1 < allowed):
                continue
            in_table = False

    # --- side-by-side boxes ------------------------------------------------
    mid = pw.width / 2
    n = len(lines)
    i = 0
    while i < n:
        run = _two_col_run(lines, i, mid, pw.width)
        if run > 1:
            gutter = _gutter(lines[i : i + run], mid)
            for ln in lines[i : i + run]:
                _assign_columns(ln, gutter)
            i += run
        else:
            i += 1

    ordered = _emit(lines)

    # --- headings & sections ----------------------------------------------
    section = ""
    sub = ""
    table_label = ""
    for ln in ordered:
        if ln.kind == "table_header":
            table_label = "Table: " + ln.text.strip()[:60]
        if ln.kind in ("table_row", "table_header"):
            ln.section = " > ".join(x for x in (section, sub, table_label) if x)
            continue
        t = ln.text.strip()
        if FOOTER_RE.search(t):
            ln.kind = "footer"
            ln.section = ""
            continue
        if is_handwritten(ln) and ln.kind == "text":
            ln.kind = "handwritten"
        elif ln.kind == "summary" or (SUMMARY_RE.match(t) and MONEY_RE.search(t)):
            ln.kind = "summary"
        elif _is_heading(ln, pw.width):
            ln.kind = "heading"
            m = HEADING_RE.match(t)
            if m and re.match(r"\d+\.\d+", m.group(1)):
                sub = t
            else:
                section, sub = t, ""
        ln.section = " > ".join(x for x in (section, sub) if x)
    return ordered


def _two_col_run(lines: list[Line], start: int, mid: float, width: float) -> int:
    """How many lines from `start` form a two-column block."""
    count = 0
    gutter_x: float | None = None
    for j in range(start, len(lines)):
        ln = lines[j]
        if ln.kind in ("table_header", "table_row"):
            break
        if j > start:
            gap = ln.y0 - lines[j - 1].y1
            if gap > 2.5 * max(ln.h, 1):
                break
        right_cells = [c for c in ln.cells if c[0].x0 >= mid * 0.85]
        left_cells = [c for c in ln.cells if c[-1].x1 <= mid * 1.15]
        right_text = " ".join(w.text for w in right_cells[0]) if len(right_cells) == 1 else ""
        right_is_value = sum(c.isalpha() for c in right_text) < 3
        if len(ln.cells) == 2 and len(right_cells) == 1 and len(left_cells) == 1 and not right_is_value:
            x = right_cells[0][0].x0
            if gutter_x is None:
                gutter_x = x
            elif abs(x - gutter_x) > 0.04 * width:
                break
            count += 1
        elif len(ln.cells) == 1 and count > 0 and (len(right_cells) == 1 or len(left_cells) == 1):
            count += 1
        else:
            break
    # need at least two genuinely split lines to call it a two-column block
    split = sum(1 for ln in lines[start : start + count] if len(ln.cells) == 2)
    return count if split >= 2 else 0


def _gutter(run: list[Line], mid: float) -> float:
    xs = [c[0].x0 for ln in run for c in ln.cells[1:]]
    return min(xs) - 1 if xs else mid


def _assign_columns(ln: Line, gutter: float) -> None:
    left = [w for w in ln.words if w.xc < gutter]
    right = [w for w in ln.words if w.xc >= gutter]
    if left and right:
        ln.column = "split"
        ln._left = left  # type: ignore[attr-defined]
        ln._right = right  # type: ignore[attr-defined]
    elif right:
        ln.column = "right"
    else:
        ln.column = "left"


def _emit(lines: list[Line]) -> list[Line]:
    out: list[Line] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.column == "full":
            out.append(ln)
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].column != "full":
            j += 1
        block = lines[i:j]
        lefts: list[Line] = []
        rights: list[Line] = []
        for b in block:
            if b.column == "split":
                l = Line(words=b._left, column="left")  # type: ignore[attr-defined]
                r = Line(words=b._right, column="right")  # type: ignore[attr-defined]
                l.cells = split_cells(l)
                r.cells = split_cells(r)
                lefts.append(l)
                rights.append(r)
            elif b.column == "right":
                rights.append(b)
            else:
                lefts.append(b)
        out.extend(lefts)
        out.extend(rights)
        i = j
    return out


def median_line_height(lines: list[Line]) -> float:
    hs = [l.h for l in lines if l.h > 0]
    return statistics.median(hs) if hs else 10.0
