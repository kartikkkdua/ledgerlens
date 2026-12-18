"""Turn an uploaded file into words per page.

Routing is per page, not per document:
  * a PDF page whose text layer has at least TEXT_LAYER_MIN_CHARS characters
    is read from the text layer (exact text, exact coordinates, no OCR cost);
  * a PDF page without one is rendered and sent to OCR;
  * a PDF page with a text layer *and* large embedded images (a typed cover
    with a pasted photo, a stamp) keeps the text layer and OCRs only the image
    areas, adding words that the text layer does not already cover;
  * PNG/JPEG uploads are always OCR'd.
"""
from __future__ import annotations

import io
import threading

import pymupdf
from PIL import Image

from .. import config
from .model import PageWords, Word
from .ocr import OcrPage, ocr_image

# Process-wide cap on concurrent OCR so a burst of scans cannot use every CPU.
OCR_SLOTS = threading.BoundedSemaphore(config.OCR_CONCURRENCY)


class Unreadable(ValueError):
    """The file cannot be parsed. Not retryable."""


Image.MAX_IMAGE_PIXELS = config.MAX_IMAGE_PIXELS


def _ocr(img: Image.Image) -> OcrPage:
    with OCR_SLOTS:
        return ocr_image(img)


def _words_from_ocr(page_no: int, op: OcrPage, scale_to: float = 1.0) -> PageWords:
    lines = []
    for ln in op.lines:
        lines.append(
            [Word(w.x0 * scale_to, w.y0 * scale_to, w.x1 * scale_to, w.y1 * scale_to, w.text, w.conf, w.ink) for w in ln]
        )
    pw = PageWords(
        page_no=page_no,
        width=op.width * scale_to,
        height=op.height * scale_to,
        words=[w for ln in lines for w in ln],
        method="ocr",
        rotation=op.rotation,
        ocr_lines=lines,
    )
    for idx, old in op.rereads.items():
        pw.notes.append(f"reread:{idx}:{old}")
    return pw


def open_pdf(data: bytes) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        raise Unreadable(f"PDF could not be opened: {e}") from e
    if doc.needs_pass:
        raise Unreadable("PDF is password protected")
    if doc.page_count == 0:
        raise Unreadable("PDF has no readable pages (file is damaged or truncated)")
    if doc.page_count > config.MAX_PDF_PAGES:
        raise Unreadable(f"PDF has {doc.page_count} pages; the limit is {config.MAX_PDF_PAGES}")
    return doc


def pdf_pages(data: bytes, on_page=None) -> list[PageWords]:
    doc = open_pdf(data)
    out: list[PageWords] = []
    for i, page in enumerate(doc):
        try:
            raw = page.get_text("words")
        except Exception as e:
            raise Unreadable(f"page {i + 1} could not be parsed: {e}") from e
        words = [Word(w[0], w[1], w[2], w[3], w[4]) for w in raw if w[4].strip()]
        chars = sum(len(w.text) for w in words)
        W, H = page.rect.width, page.rect.height
        img_area = 0.0
        img_rects = []
        try:
            for info in page.get_image_info():
                r = pymupdf.Rect(info["bbox"]) & page.rect
                if not r.is_empty:
                    img_rects.append(r)
                    img_area += r.width * r.height
        except Exception:
            pass

        if chars >= config.TEXT_LAYER_MIN_CHARS:
            pw = PageWords(i + 1, W, H, words, "text_layer")
            if img_area > 0.25 * W * H:
                # Mixed page: OCR the picture areas, keep the text layer as is.
                extra = _ocr_regions(page, img_rects, words)
                if extra:
                    pw.words.extend(extra)
                    pw.method = "text_layer+ocr"
                    pw.notes.append(f"ocr_regions:{len(img_rects)}")
            out.append(pw)
        else:
            zoom = config.OCR_RENDER_DPI / 72
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
            op = _ocr(img)
            # back to PDF points so the viewer can use one coordinate system
            pw = _words_from_ocr(i + 1, op, scale_to=1 / zoom)
            if op.rotation:
                pw.notes.append(f"rotated:{op.rotation}")
            out.append(pw)
        if on_page:
            on_page(i + 1, doc.page_count)
    return out


def _ocr_regions(page, rects, text_words: list[Word]) -> list[Word]:
    zoom = config.OCR_RENDER_DPI / 72
    found: list[Word] = []
    for r in rects:
        if r.width * r.height < 0.05 * page.rect.width * page.rect.height:
            continue
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=r)
        img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
        op = _ocr(img)
        for ln in op.lines:
            for w in ln:
                gx0, gy0 = r.x0 + w.x0 / zoom, r.y0 + w.y0 / zoom
                gx1, gy1 = r.x0 + w.x1 / zoom, r.y0 + w.y1 / zoom
                cx, cy = (gx0 + gx1) / 2, (gy0 + gy1) / 2
                covered = any(t.x0 <= cx <= t.x1 and t.y0 <= cy <= t.y1 for t in text_words)
                if not covered:
                    found.append(Word(gx0, gy0, gx1, gy1, w.text, w.conf, w.ink))
    return found


def image_pages(data: bytes) -> tuple[list[PageWords], Image.Image]:
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Image.DecompressionBombError as e:
        raise Unreadable(f"image is larger than {config.MAX_IMAGE_PIXELS} pixels") from e
    except Exception as e:
        raise Unreadable(f"image could not be decoded: {e}") from e
    op = _ocr(img)
    pw = _words_from_ocr(1, op)
    if op.rotation:
        pw.notes.append(f"rotated:{op.rotation}")
    return [pw], op.image


def render_pdf_page(data: bytes, page_no: int, dpi: int = 110) -> bytes:
    doc = pymupdf.open(stream=data, filetype="pdf")
    page = doc[page_no - 1]
    zoom = dpi / 72
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")
