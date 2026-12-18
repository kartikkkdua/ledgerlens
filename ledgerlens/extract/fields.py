"""Structured data from reading-ordered lines.

Nothing here is tied to one demo layout. It works from:
  * section headings (SUPPLIER, BILL TO, SHIP TO, REGISTRANT ...) to know
    which party a "Name:" or "GSTIN:" line belongs to,
  * "Label: value" lines and a small label dictionary,
  * table headers mapped to roles (description, qty, unit price, amount ...),
  * summary lines (subtotal, tax, charges, total).
Values that are not on the page stay None (JSON null), never 0. Printed totals
are reported as printed; disagreements become warnings, not corrections.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .layout import MONEY_RE, SUMMARY_RE
from .model import Line, Word, bbox_of

GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$")
# Fixed-format fields allow a constrained OCR fix: letters that look like
# digits (and back) are swapped only where the format demands it.
_TO_DIGIT = {"O": "0", "o": "0", "D": "0", "Q": "0", "S": "5", "s": "5", "I": "1", "l": "1", "|": "1", "B": "8", "Z": "2", "G": "6", "T": "7"}
_TO_ALPHA = {"0": "O", "5": "S", "1": "I", "8": "B", "2": "Z", "6": "G"}
GSTIN_SHAPE = "DDAAAAADDDDAXZX"  # D digit, A letter, X either, Z literal Z

ROLE_HEADINGS = [
    ("seller", re.compile(r"\b(supplier|billed from|seller|vendor|sold by|from)\b", re.I)),
    ("buyer", re.compile(r"\b(bill to|billed to|buyer|customer|invoice to|recipient)\b", re.I)),
    ("consignee", re.compile(r"\b(ship to|shipped to|consignee|deliver to|delivery address)\b", re.I)),
    ("registrant", re.compile(r"\b(registrant|taxpayer|registration profile)\b", re.I)),
]
INLINE_ROLE_KEYS = {
    "supplier": "seller", "vendor": "seller", "seller": "seller", "sold by": "seller",
    "bill to": "buyer", "buyer": "buyer", "customer": "buyer", "billed to": "buyer",
    "ship to": "consignee", "consignee": "consignee",
    "manufacturer": "manufacturer", "manufactured by": "manufacturer", "make": "manufacturer",
    "from": "seller", "billed by": "seller", "issued by": "seller",
}
NAME_KEYS = {"legal name", "name", "company", "business name", "registered name"}
ALIAS_KEYS = {"trade name"}
CURRENCIES = {"INR", "USD", "EUR", "GBP", "AED", "SGD", "AUD", "CAD", "JPY", "CHF"}
SYMBOLS = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP"}
MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december"
DATE_RE = re.compile(
    rf"\b(\d{{1,2}}[ -]({MONTHS})[a-z]*[ -,]*\d{{4}}|\d{{1,2}}[/.-]\d{{1,2}}[/.-]\d{{2,4}}|\d{{4}}-\d{{2}}-\d{{2}})\b",
    re.I,
)
KV_RE = re.compile(r"^([A-Za-z][A-Za-z /#.&()-]{0,40}?)\s*[:]\s*(.+)$")


# ---------------------------------------------------------------- helpers ---
def parse_number(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    s = raw.strip().replace("INR", "").replace("₹", "").replace("$", "").replace("€", "").strip()
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace(",", "").replace(" ", "")
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    return -v if neg else v


def plain(d: Decimal) -> str:
    return format(d.normalize(), "f")


def num(v: Decimal | None) -> float | None:
    return None if v is None else float(v)


def normalise_date(raw: str) -> str | None:
    raw = re.sub(r"\s+", " ", raw.replace(",", " ")).strip()
    for fmt in ("%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(raw.title() if "%b" in fmt or "%B" in fmt else raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def fix_gstin(raw: str) -> tuple[str, bool, bool]:
    """Return (value, format_valid, was_corrected)."""
    v = re.sub(r"[\s-]", "", raw.upper()) if GSTIN_RE.match(re.sub(r"[\s]", "", raw.upper())) else raw.strip()
    if GSTIN_RE.match(v):
        return v, True, False
    cand = re.sub(r"\s", "", raw)
    if len(cand) != 15:
        return raw.strip(), False, False
    out = []
    for ch, kind in zip(cand, GSTIN_SHAPE):
        if kind == "D" and not ch.isdigit():
            ch = _TO_DIGIT.get(ch, ch)
        elif kind == "A" and not ch.isalpha():
            ch = _TO_ALPHA.get(ch, ch)
        elif kind == "Z" and ch != "Z":
            ch = "Z" if ch in "2z" else ch
        out.append(ch.upper())
    fixed = "".join(out)
    if GSTIN_RE.match(fixed):
        return fixed, True, True
    return raw.strip(), False, False


def norm_bbox(b: tuple[float, float, float, float], W: float, H: float) -> list[float]:
    return [round(b[0] / W, 4), round(b[1] / H, 4), round(b[2] / W, 4), round(b[3] / H, 4)]


@dataclass
class PageCtx:
    page_no: int
    width: float
    height: float
    lines: list[Line]
    method: str


@dataclass
class Evidence:
    page: int
    bbox: list[float]
    anchor: str  # the exact line text the value was read from
    confidence: float
    source: str  # text_layer | ocr | text_layer+ocr


@dataclass
class Extracted:
    doc_type: str = "other"
    title: str = ""
    fields: list[dict] = field(default_factory=list)
    parties: list[dict] = field(default_factory=list)
    invoice: dict | None = None
    tables: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)


def _ev(ctx: PageCtx, words: list[Word], anchor: str) -> dict:
    conf = min(w.conf for w in words) if words else 0
    return {
        "page": ctx.page_no,
        "bbox": norm_bbox(bbox_of(words), ctx.width, ctx.height) if words else None,
        "anchor": anchor,
        "confidence": round(conf, 1),
        "source": ctx.method,
    }


def _value_words(line: Line, value: str) -> list[Word]:
    """Words of `line` that make up `value` (for a tight bbox)."""
    toks = value.split()
    if not toks:
        return line.words
    ws = line.words
    for i in range(len(ws)):
        if ws[i].text == toks[0] or toks[0] in ws[i].text:
            return ws[i : i + len(toks)] or ws
    return ws


# -------------------------------------------------------------- doc type ---
def classify(pages: list[PageCtx]) -> tuple[str, str]:
    first = pages[0].lines if pages else []
    title = ""
    for ln in first[:4]:
        if len(ln.text) > 3 and ln.kind != "footer":
            title = ln.text.strip()
            break
    head = " ".join(l.text for l in first[:8]).lower()
    body = " ".join(l.text for p in pages[:3] for l in p.lines).lower()
    rules = [
        ("credit_note", r"credit note|debit note"),
        ("registration", r"registration (record|certificate)|gst registration"),
        ("register", r"\bregister\b|\bledger\b|gstr"),
        ("invoice", r"\binvoice\b|\bbill\b|delivery challan"),
        ("agreement", r"\bagreement\b|\bcontract\b"),
        ("notice", r"\bnotice\b"),
        ("receipt_log", r"receiving|receipt"),
    ]
    for scope in (title.lower(), head, body):
        for name, pat in rules:
            if re.search(pat, scope):
                return name, title
    return "other", title


# ---------------------------------------------------------------- parties ---
def extract_parties(pages: list[PageCtx], out: Extracted) -> None:
    parties: dict[tuple[str, str], dict] = {}

    def add(role: str, key: str, value: str, ctx: PageCtx, line: Line, alias: bool = False):
        value = value.strip().strip(".")
        if not value:
            return
        ev = _ev(ctx, _value_words(line, value), line.text.strip())
        # one party per (role, page-group); repeated control copies add citations
        slot = (role, "main")
        p = parties.setdefault(slot, {"role": role, "name": None, "aliases": [], "gstin": None,
                                      "gstin_format_valid": None, "gstin_raw": None,
                                      "citations": {}, "_pages": set()})
        if key == "gstin":
            fixed, valid, corrected = fix_gstin(value)
            if p["gstin"] is None:
                p["gstin"], p["gstin_format_valid"] = fixed, valid
                if corrected:
                    p["gstin_raw"] = value
                    out.warnings.append({
                        "code": "ocr_value_normalised", "severity": "review", "page": ctx.page_no,
                        "bbox": ev["bbox"],
                        "message": f"GSTIN read as '{value}' and normalised to '{fixed}' using the GSTIN "
                                   f"character pattern. Confirm against the image.",
                    })
                p["citations"]["gstin"] = ev
            elif p["gstin"] == fixed:
                p["citations"].setdefault("gstin_repeats", []).append(ev["page"])
            elif valid and not p["gstin_format_valid"]:
                # an earlier copy was misread; a later repeated copy reads cleanly
                p["gstin_raw"] = p["gstin"]
                p["gstin"], p["gstin_format_valid"] = fixed, True
                p["citations"]["gstin"] = ev
                how = (f"was read as '{value}' and normalised to '{fixed}' using the GSTIN character pattern"
                       if corrected else f"reads '{fixed}'")
                out.warnings.append({
                    "code": "ocr_value_from_repeat", "severity": "review", "page": ctx.page_no, "bbox": ev["bbox"],
                    "message": f"GSTIN on an earlier page read as '{p['gstin_raw']}' (not a valid GSTIN). The copy on "
                               f"page {ctx.page_no} {how}; that value is used. Confirm against the image.",
                })
            elif valid and p["gstin_format_valid"] and fixed != p["gstin"]:
                out.warnings.append({
                    "code": "conflicting_party_value", "severity": "review", "page": ctx.page_no, "bbox": ev["bbox"],
                    "message": f"{role} GSTIN '{fixed}' differs from '{p['gstin']}' on an earlier page.",
                })
        elif alias:
            if value not in p["aliases"]:
                p["aliases"].append(value)
                p["citations"].setdefault("aliases", []).append(ev)
        else:
            if p["name"] is None:
                p["name"] = value
                p["citations"]["name"] = ev
            elif p["name"].lower() == value.lower():
                p["citations"].setdefault("name_repeats", []).append(ev["page"])
            else:
                out.warnings.append({
                    "code": "conflicting_party_value", "severity": "review", "page": ctx.page_no,
                    "bbox": ev["bbox"],
                    "message": f"{role} name '{value}' differs from '{p['name']}' on an earlier page.",
                })
        p["_pages"].add(ctx.page_no)

    for ctx in pages:
        role: str | None = None
        expecting_name = False
        for ln in ctx.lines:
            t = ln.text.strip()
            if ln.kind == "heading" or (len(t) < 40 and ln.kind == "text" and t.isupper()):
                role = None
                for r, pat in ROLE_HEADINGS:
                    if pat.search(t):
                        role = r
                        break
                expecting_name = role is not None
                continue
            if ln.kind in ("table_header", "table_row", "summary", "footer"):
                role, expecting_name = None, False
                continue
            m = KV_RE.match(t)
            if m:
                key = m.group(1).strip().lower()
                val = m.group(2).strip()
                if key in INLINE_ROLE_KEYS:
                    add(INLINE_ROLE_KEYS[key], "name", val, ctx, ln)
                    continue
                if role and (key in NAME_KEYS):
                    add(role, "name", val, ctx, ln)
                    expecting_name = False
                elif role and key in ALIAS_KEYS:
                    add(role, "name", val, ctx, ln, alias=True)
                elif role and "gstin" in key:
                    add(role, "gstin", val, ctx, ln)
                elif "gstin" in key and role is None:
                    pass  # document-level GSTIN (e.g. a register header) - kept as a field only
                continue
            if role and expecting_name and ln.kind in ("text", "heading") and len(t) < 80:
                add(role, "name", t, ctx, ln)
                expecting_name = False

    for p in parties.values():
        p["pages"] = sorted(p.pop("_pages"))
        out.parties.append(p)


# ---------------------------------------------------------- header fields ---
def extract_header_fields(pages: list[PageCtx], out: Extracted) -> dict:
    found: dict[str, dict] = {}

    def put(name: str, value, raw: str, ctx: PageCtx, line: Line, words: list[Word] | None = None):
        if name in found or value in (None, ""):
            return
        ev = _ev(ctx, words or _value_words(line, raw), line.text.strip())
        found[name] = {"name": name, "value": value, "raw": raw, **ev}

    for ctx in pages:
        for idx, ln in enumerate(ctx.lines):
            t = ln.text.strip()
            m = KV_RE.match(t)
            if m:
                key, val = m.group(1).strip().lower(), m.group(2).strip()
                if re.search(r"(invoice|document|bill|credit note|note)\s*(no|number|#)", key) or key in ("invoice", "doc no", "document no."):
                    put("invoice_number", val.split()[0], val.split()[0], ctx, ln)
                elif key in ("date", "invoice date", "doc date", "document date", "dated", "bill date"):
                    d = DATE_RE.search(val)
                    if d:
                        put("date", normalise_date(d.group(0)) or d.group(0), d.group(0), ctx, ln)
                elif "currency" in key:
                    c = re.search(r"\b([A-Z]{3})\b", val)
                    if c:
                        put("currency", c.group(1), c.group(1), ctx, ln)
                elif "original invoice" in key or "against invoice" in key or "reference invoice" in key:
                    put("reference_document", val.split()[0], val.split()[0], ctx, ln)
                elif key in ("terms", "payment terms"):
                    put("payment_terms", val, val, ctx, ln)
            if ctx.page_no == 1 and idx < 8:
                mi = re.search(r"\b(?:tax\s+)?(?:invoice|credit note|bill)\s+(?:no\.?\s*|number\s*|#\s*)?([A-Z0-9][A-Z0-9/-]*\d[A-Z0-9/-]*)", t, re.I)
                if mi and "invoice_number" not in found:
                    put("invoice_number", mi.group(1), mi.group(1), ctx, ln)
                # "NST-441 | 02 DEC 2026 | INR | ..." style banner
                parts = [p.strip() for p in t.split("|")]
                if len(parts) >= 3:
                    for ptxt in parts:
                        if ptxt.upper() in CURRENCIES:
                            put("currency", ptxt.upper(), ptxt, ctx, ln)
                        d = DATE_RE.fullmatch(ptxt)
                        if d:
                            put("date", normalise_date(ptxt) or ptxt, ptxt, ctx, ln)
                        if re.fullmatch(r"[A-Z]{1,6}-?\d[\w-]*", ptxt) and "invoice_number" not in found and idx < 3:
                            put("invoice_number_banner", ptxt, ptxt, ctx, ln)
                d = DATE_RE.search(t)
                if d and "date" not in found and ("date" in t.lower() or len(parts) >= 3):
                    put("date", normalise_date(d.group(0)) or d.group(0), d.group(0), ctx, ln)
                c = re.search(r"currency\s*:?\s*([A-Z]{3})", t, re.I)
                if c:
                    put("currency", c.group(1).upper(), c.group(1), ctx, ln)
    if "date" not in found and pages:
        for ln in pages[0].lines[:10]:
            d = DATE_RE.search(ln.text)
            if d:
                put("date", normalise_date(d.group(0)) or d.group(0), d.group(0), pages[0], ln)
                break
    if "invoice_number" not in found and "invoice_number_banner" in found:
        found["invoice_number"] = {**found["invoice_number_banner"], "name": "invoice_number"}
    found.pop("invoice_number_banner", None)
    if "currency" not in found:
        for ctx in pages:
            for ln in ctx.lines:
                if ln.kind == "table_header":
                    c = re.search(r"\b(INR|USD|EUR|GBP|AED|SGD)\b", ln.text)
                    if c:
                        put("currency", c.group(1), c.group(1), ctx, ln)
                for sym, code in SYMBOLS.items():
                    if sym in ln.text and "currency" not in found:
                        put("currency", code, sym, ctx, ln)
    out.fields.extend(found.values())
    return found


# ------------------------------------------------------------ line items ---
def map_header(cells: list[str]) -> list[str]:
    roles: list[str] = []
    for c in cells:
        t = c.lower()
        if re.search(r"descr|particular|goods|details|item name|product|service", t):
            r = "description"
        elif re.search(r"\bsku\b|code|part no", t):
            r = "sku"
        elif re.search(r"\bhsn\b|\bsac\b", t):
            r = "hsn"
        elif re.search(r"qty|quantity", t):
            r = "quantity"
        elif re.search(r"\buom\b|^unit$|units", t):
            r = "uom"
        elif re.search(r"tax\s*%|gst\s*%|tax rate|gst rate|^gst$|^igst$|^vat$|^tax$", t):
            r = "tax_rate"
        elif re.search(r"unit price|unit cost|\brate\b|\bprice\b", t):
            r = "unit_price"
        elif re.search(r"amount|taxable|total|value|net", t):
            r = "amount"
        elif re.search(r"^item$", t):
            r = "description"
        else:
            r = "other"
        roles.append(r)
    if "description" not in roles and "sku" in roles:
        roles[roles.index("sku")] = "description"
    amts = [i for i, r in enumerate(roles) if r == "amount"]
    for i in amts[:-1]:  # keep the rightmost money column as the line amount
        roles[i] = "other_amount"
    return roles


def _assign(row: Line, header: Line) -> list[list[Word]]:
    hc = header.cells
    bounds = [(hc[i][-1].x1 + hc[i + 1][0].x0) / 2 for i in range(len(hc) - 1)]
    cols: list[list[Word]] = [[] for _ in hc]
    for w in row.words:
        k = 0
        while k < len(bounds) and w.xc >= bounds[k]:
            k += 1
        cols[k].append(w)
    return cols


def extract_tables(pages: list[PageCtx], out: Extracted) -> list[dict]:
    tables: list[dict] = []
    for ctx in pages:
        header: Line | None = None
        cur: dict | None = None
        for ln in ctx.lines:
            if ln.kind == "table_header":
                header = ln
                cells = [" ".join(w.text for w in c) for c in ln.cells]
                cur = {"id": f"p{ctx.page_no}t{len(tables) + 1}", "page": ctx.page_no, "header": cells,
                       "roles": map_header(cells),
                       "header_bbox": norm_bbox(bbox_of(ln.words), ctx.width, ctx.height), "rows": []}
                tables.append(cur)
                continue
            if ln.kind == "table_row" and header is not None and cur is not None:
                cols = _assign(ln, header)
                cells = [" ".join(w.text for w in c) if c else None for c in cols]
                confs = [round(min(w.conf for w in c), 1) if c else None for c in cols]
                hand = sum(1 for w in ln.words if w.ink) > len(ln.words) / 2
                cur["rows"].append({
                    "cells": cells,
                    "cell_conf": confs,
                    "cell_bbox": [norm_bbox(bbox_of(c), ctx.width, ctx.height) if c else None for c in cols],
                    "bbox": norm_bbox(bbox_of(ln.words), ctx.width, ctx.height),
                    "page": ctx.page_no,
                    "handwritten": hand,
                    "_line": ln,
                })
            elif ln.kind != "table_row":
                header = None if ln.kind not in ("table_row",) else header
    out.tables = tables
    return tables


QTY_RE = re.compile(r"^\s*(-?[\d,]*\.?\d+)\s*([A-Za-z]{1,6})?\s*$")


NUMBER_REVIEW_CONF = 85.0


def build_line_items(tables: list[dict], out: Extracted) -> list[dict]:
    items: list[dict] = []
    corroborated: list[tuple[int, list[float], set]] = []
    for t in tables:
        roles = t["roles"]
        if "description" not in roles or not ({"amount", "quantity", "unit_price"} & set(roles)):
            continue
        for row in t["rows"]:
            vals = {r: (row["cells"][i] if i < len(row["cells"]) else None) for i, r in enumerate(roles)}
            boxes = {r: (row["cell_bbox"][i] if i < len(row["cell_bbox"]) else None) for i, r in enumerate(roles)}
            confs = {r: (row["cell_conf"][i] if i < len(row["cell_conf"]) else None) for i, r in enumerate(roles)}
            qty_raw = vals.get("quantity")
            qty = uom = None
            if qty_raw:
                m = QTY_RE.match(qty_raw)
                if m:
                    qty = parse_number(m.group(1))
                    uom = m.group(2)
            if vals.get("uom"):
                uom = vals["uom"]
            price = parse_number(vals.get("unit_price"))
            amount = parse_number(vals.get("amount"))
            tax_rate = vals.get("tax_rate")
            item = {
                "index": len(items) + 1,
                "page": row["page"],
                "sku": vals.get("sku"),
                "description": vals.get("description"),
                "hsn": vals.get("hsn"),
                "quantity": num(qty),
                "uom": uom,
                "unit_price": num(price),
                "tax_rate": tax_rate,
                "amount": num(amount),
                "raw": {k: v for k, v in vals.items() if k not in ("other",)},
                "bbox": row["bbox"],
                "cell_bbox": {k: v for k, v in boxes.items() if v},
                "handwritten": row["handwritten"],
                "missing": [k for k in ("description", "quantity", "unit_price", "amount") if k in roles and (
                    {"quantity": qty, "unit_price": price, "amount": amount}.get(k, 1) is None
                    if k != "description" else not vals.get("description"))],
                "not_on_document": [k for k in ("quantity", "unit_price", "amount") if k not in roles],
            }
            # unreadable values: keep null, say what the arithmetic implies
            if qty is None and qty_raw and price and amount:
                implied = amount / price
                out.warnings.append({
                    "code": "unreadable_value", "severity": "review", "page": row["page"],
                    "bbox": boxes.get("quantity") or row["bbox"],
                    "message": f"Line {item['index']}: quantity read as '{qty_raw}' is not a number; left empty. "
                               f"amount ÷ unit price = {plain(implied)} (hint only, not applied).",
                })
            if qty is not None and price is not None and amount is not None:
                if abs(qty * price - amount) > Decimal("0.01") * max(1, len(str(qty))):
                    out.warnings.append({
                        "code": "row_arithmetic_mismatch", "severity": "review", "page": row["page"],
                        "bbox": row["bbox"],
                        "message": f"Line {item['index']}: {qty} × {price} = {qty * price}, printed amount {amount}.",
                    })
            agrees = (qty is not None and price is not None and amount is not None
                      and abs(qty * price - amount) <= Decimal("0.01") * max(1, len(str(qty))))
            weak = [k for k in ("quantity", "unit_price", "amount")
                    if confs.get(k) is not None and out_source_is_ocr(row) and confs[k] < NUMBER_REVIEW_CONF]
            if weak and agrees:
                # quantity x price = amount with all three as read: the arithmetic
                # corroborates the low-confidence reading, so no review needed
                item["corroborated"] = weak
                corroborated.append((row["page"], row["bbox"], {vals.get(k) for k in weak}))
                out.warnings.append({
                    "code": "ocr_corroborated", "severity": "info", "page": row["page"], "bbox": row["bbox"],
                    "message": f"Line {item['index']}: low OCR confidence on {', '.join(weak)} "
                               f"({', '.join(repr(vals.get(k)) for k in weak)}), confirmed by row arithmetic "
                               f"{plain(qty)} × {price} = {amount}.",
                })
            for k in weak if not agrees else []:
                out.warnings.append({
                    "code": "low_confidence_number", "severity": "review", "page": row["page"],
                    "bbox": boxes.get(k), "message": f"Line {item['index']} {k} '{vals.get(k)}' read with "
                                                      f"confidence {confs[k]:.0f} and the row arithmetic does not "
                                                      f"confirm it; verify against the image.",
                })
            items.append(item)
    # drop generic OCR flags that the arithmetic has settled
    if corroborated:
        def settled(w: dict) -> bool:
            if w.get("code") not in ("low_confidence_text", "illegible_region") or not w.get("bbox"):
                return False
            cx, cy = (w["bbox"][0] + w["bbox"][2]) / 2, (w["bbox"][1] + w["bbox"][3]) / 2
            for page, bb, texts in corroborated:
                if w["page"] == page and bb[0] <= cx <= bb[2] and bb[1] <= cy <= bb[3] and w.get("text_read") in texts:
                    return True
            return False
        out.warnings[:] = [w for w in out.warnings if not settled(w)]
    return items


def out_source_is_ocr(row: dict) -> bool:
    ln: Line = row["_line"]
    return any(w.conf < 100 for w in ln.words)


# ------------------------------------------------------------------ totals ---
def _summary_role(label: str) -> str | None:
    l = label.lower()
    if l.startswith("page sub") or "page subtotal" in l:
        return "page_subtotal"
    if re.search(r"sub\s*-?total|net taxable|taxable value|net amount|net value", l):
        return "subtotal"
    if re.search(r"\b(igst|cgst|sgst|utgst|gst|vat|tax|cess)\b", l) and "excl" not in l:
        return "tax"
    if re.search(r"handling|freight|shipping|carriage|delivery charge|packing|insurance|round", l):
        return "charge"
    if re.search(r"discount|rebate", l):
        return "discount"
    if re.search(r"amount due|grand total|printed total|invoice total|total amount|balance due|amount payable|^total\b|total due", l):
        return "total"
    return None


def extract_totals(pages: list[PageCtx], out: Extracted) -> dict:
    totals: dict = {"subtotal": None, "taxes": [], "charges": [], "discounts": [], "total": None, "page_subtotals": []}
    for ctx in pages:
        for ln in ctx.lines:
            if ln.kind not in ("summary", "text"):
                continue
            t = ln.text.strip()
            if not SUMMARY_RE.match(t):
                continue
            m = MONEY_RE.search(t)
            if not m:
                continue
            label = t[: m.start()].strip(" :-").replace("INR", "").strip(" :")
            role = _summary_role(label)
            if role is None:
                continue
            val = parse_number(m.group(0))
            words = [w for w in ln.words if m.group(0).replace(",", "") in w.text.replace(",", "")] or ln.words
            entry = {"label": label, "value": num(val), "raw": m.group(0), **_ev(ctx, words, t)}
            if role == "page_subtotal":
                totals["page_subtotals"].append(entry)
            elif role == "tax":
                totals["taxes"].append(entry)
            elif role == "charge":
                totals["charges"].append(entry)
            elif role == "discount":
                totals["discounts"].append(entry)
            elif totals[role] is None:
                totals[role] = entry
    return totals


def reconcile(items: list[dict], totals: dict, out: Extracted) -> dict:
    checks = []
    amounts = [Decimal(str(i["amount"])) for i in items if i["amount"] is not None]
    missing_amounts = sum(1 for i in items if i["amount"] is None)
    rows_sum = sum(amounts, Decimal("0"))

    def check(name: str, expected: Decimal, observed: Decimal | None, about: dict | None, explain: str):
        if observed is None:
            return
        diff = observed - expected
        status = "ok" if abs(diff) <= Decimal("0.01") else "mismatch"
        c = {"check": name, "computed": float(expected), "printed": float(observed), "difference": float(diff),
             "status": status, "explain": explain}
        if about:
            c["page"], c["bbox"] = about.get("page"), about.get("bbox")
        checks.append(c)
        if status == "mismatch":
            out.warnings.append({
                "code": "total_mismatch", "severity": "error", "page": c.get("page"), "bbox": c.get("bbox"),
                "message": f"{explain}: computed {expected:,.2f}, printed {observed:,.2f} "
                           f"(difference {diff:,.2f}). Printed value kept as printed.",
            })

    def D(e):
        return None if e is None or e["value"] is None else Decimal(str(e["value"]))

    if items:
        for ps in totals["page_subtotals"]:
            page_sum = sum((Decimal(str(i["amount"])) for i in items if i["page"] == ps["page"] and i["amount"] is not None), Decimal("0"))
            check(f"page {ps['page']} rows vs page subtotal", page_sum, D(ps), ps, f"Rows on page {ps['page']} vs printed page subtotal")
        if totals["subtotal"]:
            check("rows vs subtotal", rows_sum, D(totals["subtotal"]), totals["subtotal"], "Sum of line amounts vs printed subtotal")
    base = D(totals["subtotal"]) if totals["subtotal"] else (rows_sum if items else None)
    if totals["total"] and base is not None:
        add = sum((D(x) or 0 for x in totals["taxes"] + totals["charges"]), Decimal("0"))
        sub = sum((abs(D(x) or 0) for x in totals["discounts"]), Decimal("0"))
        parts = "subtotal" if totals["subtotal"] else "sum of line amounts"
        if totals["taxes"]:
            parts += " + tax"
        if totals["charges"]:
            parts += " + charges"
        if totals["discounts"]:
            parts += " - discounts"
        check("total", base + add - sub, D(totals["total"]), totals["total"], f"{parts[0].upper() + parts[1:]} vs printed total")
    if missing_amounts:
        out.warnings.append({"code": "incomplete_rows", "severity": "review", "page": None, "bbox": None,
                             "message": f"{missing_amounts} line item(s) have no readable amount; sums exclude them."})
    return {"rows_sum": float(rows_sum) if items else None, "rows_counted": len(amounts),
            "rows_missing_amount": missing_amounts, "checks": checks}


# ----------------------------------------------------------- OCR warnings ---
def ocr_warnings(pages: list[PageCtx], out: Extracted, review_conf: float, illegible_conf: float) -> None:
    for ctx in pages:
        if "ocr" not in ctx.method:
            continue
        for ln in ctx.lines:
            hand = bool(ln.words) and sum(1 for w in ln.words if w.ink) > len(ln.words) / 2
            if ln.kind == "handwritten" or (hand and ln.kind not in ("table_row",)):
                sev = "review" if ln.conf >= review_conf else "illegible" if ln.conf < illegible_conf else "review"
                out.warnings.append({
                    "code": "handwritten_note", "severity": sev, "page": ctx.page_no,
                    "bbox": norm_bbox(bbox_of(ln.words), ctx.width, ctx.height),
                    "text_read": ln.text, "confidence": round(ln.conf, 1),
                    "message": f"Handwritten/pen annotation read as \"{ln.text}\" (confidence {ln.conf:.0f}). "
                               + ("Legible; confirm wording." if ln.conf >= 85 else
                                  "Illegible; not used as fact." if ln.conf < illegible_conf else
                                  "Ambiguous; confirm against the image."),
                })
                ln.flagged, ln.flag_reason = True, "handwritten"
                continue
            # low-confidence words grouped into regions
            run: list[Word] = []
            for w in ln.words + [None]:  # type: ignore[list-item]
                if w is not None and w.conf < review_conf:
                    run.append(w)
                    continue
                if run:
                    c = min(x.conf for x in run)
                    illegible = c < illegible_conf
                    out.warnings.append({
                        "code": "illegible_region" if illegible else "low_confidence_text",
                        "severity": "illegible" if illegible else "review",
                        "page": ctx.page_no,
                        "bbox": norm_bbox(bbox_of(run), ctx.width, ctx.height),
                        "text_read": " ".join(x.text for x in run),
                        "confidence": round(c, 1),
                        "message": ("Region could not be read reliably; not transcribed as fact. "
                                    if illegible else "Low-confidence OCR; verify. ")
                                   + f"Read as \"{' '.join(x.text for x in run)}\".",
                    })
                    ln.flagged, ln.flag_reason = True, "illegible" if illegible else "low_confidence"
                    run = []
        hand_rows = [ln for ln in ctx.lines if ln.kind == "table_row" and sum(1 for w in ln.words if w.ink) > len(ln.words) / 2]
        if hand_rows:
            out.warnings.append({
                "code": "handwritten_table", "severity": "review", "page": ctx.page_no,
                "bbox": norm_bbox(bbox_of([w for l in hand_rows for w in l.words]), ctx.width, ctx.height),
                "message": f"{len(hand_rows)} handwritten table rows on page {ctx.page_no}. Handwritten counts are "
                           f"OCR'd with lower reliability; verify each count against the image before use.",
            })
