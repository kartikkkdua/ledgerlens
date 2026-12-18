"""Extraction entry point: bytes in, one JSON-ready dict out.

The output contract (also in LLD/api.md):
{
  "doc_type", "title", "page_count",
  "pages": [{"page", "width", "height", "method", "rotation", "mean_confidence",
             "lines": [{"id", "text", "bbox", "kind", "section", "column", "confidence",
                        "handwritten", "flagged", "flag_reason"}]}],
  "fields":   [{"name", "value", "raw", "page", "bbox", "anchor", "confidence", "source"}],
  "parties":  [{"role", "name", "aliases", "gstin", "gstin_format_valid", "citations", "pages"}],
  "invoice":  {"number", "date", "currency", "line_items": [...], "totals": {...},
               "reconciliation": {...}} | null,
  "tables":   [{"id", "page", "header", "roles", "rows": [{"cells", "bbox", ...}]}],
  "warnings": [{"code", "severity", "page", "bbox", "message", ...}]
}
All bboxes are [x0, y0, x1, y1] as fractions of the (upright) page.
"""
from __future__ import annotations

from .. import config
from . import fields as F
from .layout import is_handwritten, order_page
from .sources import Unreadable, image_pages, pdf_pages

PDF_MAGIC = b"%PDF"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"


def sniff(data: bytes) -> str | None:
    if data.startswith(PDF_MAGIC) or data[:1024].find(PDF_MAGIC) != -1:
        return "application/pdf"
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    return None


def extract(data: bytes, mime: str, on_page=None) -> tuple[dict, object | None]:
    """Returns (result, upright_image_or_None). Raises Unreadable."""
    upright = None
    if mime == "application/pdf":
        pws = pdf_pages(data, on_page=on_page)
    elif mime in ("image/png", "image/jpeg"):
        pws, upright = image_pages(data)
    else:
        raise Unreadable(f"unsupported type {mime}")

    ctxs: list[F.PageCtx] = []
    pages_out = []
    notes_warn = []
    for pw in pws:
        lines = order_page(pw)
        ctxs.append(F.PageCtx(pw.page_no, pw.width, pw.height, lines, pw.method))
        for n in pw.notes:
            if n.startswith("rotated:"):
                notes_warn.append({"code": "rotated_input", "severity": "info", "page": pw.page_no, "bbox": None,
                                   "message": f"Page {pw.page_no} was rotated {n.split(':')[1]}° before OCR; "
                                              f"citations refer to the upright page."})
            elif n.startswith("ocr_regions:"):
                notes_warn.append({"code": "mixed_page", "severity": "info", "page": pw.page_no, "bbox": None,
                                   "message": f"Page {pw.page_no} has a text layer and pictures; picture areas were OCR'd."})
    out = F.Extracted()
    out.doc_type, out.title = F.classify(ctxs)
    F.ocr_warnings(ctxs, out, config.OCR_WORD_REVIEW_CONF, config.OCR_ILLEGIBLE_CONF)
    F.extract_parties(ctxs, out)
    header = F.extract_header_fields(ctxs, out)
    if out.doc_type not in ("invoice", "credit_note") and "invoice_number" in header:
        h = header.pop("invoice_number")
        h["name"] = "document_reference"
        header["document_reference"] = h
    tables = F.extract_tables(ctxs, out)
    invoice = None
    if out.doc_type in ("invoice", "credit_note") or any(
        "amount" in t["roles"] and "description" in t["roles"] for t in tables
    ):
        items = F.build_line_items(tables, out)
        totals = F.extract_totals(ctxs, out)
        if items or totals["total"]:
            rec = F.reconcile(items, totals, out)
            invoice = {
                "number": header.get("invoice_number", {}).get("value"),
                "date": header.get("date", {}).get("value"),
                "currency": header.get("currency", {}).get("value"),
                "vendor": next((p["name"] for p in out.parties if p["role"] == "seller"), None),
                "line_items": items,
                "totals": totals,
                "reconciliation": rec,
            }
            for k, label in (("number", "invoice number"), ("date", "date"), ("currency", "currency"), ("vendor", "vendor")):
                if invoice[k] is None:
                    out.warnings.append({"code": "field_not_found", "severity": "info", "page": None, "bbox": None,
                                         "message": f"No {label} found on the document; left empty."})

    for ctx in ctxs:
        lines_out = []
        for i, ln in enumerate(ctx.lines):
            lines_out.append({
                "id": f"p{ctx.page_no}-l{i + 1}",
                "text": ln.text,
                "bbox": F.norm_bbox((ln.x0, ln.y0, ln.x1, ln.y1), ctx.width, ctx.height),
                "kind": ln.kind,
                "section": ln.section,
                "column": ln.column,
                "confidence": round(ln.conf, 1),
                "handwritten": is_handwritten(ln),
                "flagged": ln.flagged,
                "flag_reason": ln.flag_reason,
            })
        confs = [w.conf for ln in ctx.lines for w in ln.words]
        pw = next(p for p in pws if p.page_no == ctx.page_no)
        pages_out.append({
            "page": ctx.page_no,
            "width": round(ctx.width, 2),
            "height": round(ctx.height, 2),
            "method": ctx.method,
            "rotation": pw.rotation,
            "mean_confidence": round(sum(confs) / len(confs), 1) if confs else None,
            "lines": lines_out,
        })

    for t in tables:
        for r in t["rows"]:
            r.pop("_line", None)
    result = {
        "doc_type": out.doc_type,
        "title": out.title,
        "page_count": len(pages_out),
        "pages": pages_out,
        "fields": out.fields,
        "parties": out.parties,
        "invoice": invoice,
        "tables": [{k: v for k, v in t.items()} for t in tables],
        "warnings": notes_warn + out.warnings,
    }
    return result, upright
