"""Tesseract OCR for scanned pages and photos.

Only called for pages that have no usable text layer (see pipeline.route_page).
Steps for one page image:
  1. greyscale + upscale towards ~300 dpi (scans in the wild are often 150 dpi)
  2. orientation: Tesseract OSD when installed, else try 0/90/180/270 on a
     thumbnail and keep the best mean confidence
  3. one OCR pass in "uniform block" mode (psm 6), which keeps table rows on
     one line far better than automatic page segmentation for invoices
  4. any line with low confidence words is cropped and re-read as a single
     line at a larger scale (psm 7). The re-read is kept only if it is clearly
     more confident; otherwise the line stays flagged for review.
Every call to the tesseract binary has a timeout so a pathological image
cannot hold a worker forever.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
import pytesseract
from PIL import Image, ImageOps

from .. import config
from .model import Word


class OcrUnavailable(RuntimeError):
    """Tesseract binary missing or timed out. Treated as a transient failure."""


@dataclass
class OcrPage:
    width: int  # pixels of the upright image (before our upscale)
    height: int
    rotation: int
    lines: list[list[Word]]  # Tesseract's own line grouping, reading order
    image: Image.Image  # upright image at original scale, for crops/rendering
    rereads: dict[int, str]  # line index -> text of the first read it replaced


_HAS_OSD: bool | None = None


def has_osd() -> bool:
    global _HAS_OSD
    if _HAS_OSD is None:
        try:
            _HAS_OSD = "osd" in pytesseract.get_languages(config="")
        except Exception:
            _HAS_OSD = False
    return _HAS_OSD


def _scale_for(img: Image.Image) -> float:
    # Aim for ~2400 px across an A4-ish page; never shrink, never more than 3x.
    target = 2400
    longest_side_is_width = img.width >= img.height * 0.6
    base = img.width if longest_side_is_width else img.height * 0.7
    return max(1.0, min(3.0, target / max(base, 1)))


def _prep(img: Image.Image, scale: float) -> Image.Image:
    g = img.convert("L")
    if scale != 1.0:
        g = g.resize((int(g.width * scale), int(g.height * scale)), Image.LANCZOS)
    return ImageOps.autocontrast(g)


def _data(img: Image.Image, psm: int) -> dict:
    try:
        return pytesseract.image_to_data(
            img,
            output_type=pytesseract.Output.DICT,
            config=f"--psm {psm} -c preserve_interword_spaces=1",
            timeout=config.OCR_PAGE_TIMEOUT_S,
        )
    except RuntimeError as e:  # pytesseract raises RuntimeError on timeout
        raise OcrUnavailable(f"tesseract timed out after {config.OCR_PAGE_TIMEOUT_S}s") from e
    except pytesseract.TesseractNotFoundError as e:
        raise OcrUnavailable("tesseract binary not found") from e


def _mean_conf(d: dict) -> float:
    confs = [float(c) for c, t in zip(d["conf"], d["text"]) if t.strip() and float(c) >= 0]
    return sum(confs) / len(confs) if confs else 0.0


def detect_rotation(img: Image.Image) -> int:
    """Degrees (clockwise) the image must be turned to be upright."""
    thumb = img.convert("L")
    if max(thumb.size) > 1800:
        f = 1800 / max(thumb.size)
        thumb = thumb.resize((int(thumb.width * f), int(thumb.height * f)))
    if has_osd():
        try:
            osd = pytesseract.image_to_osd(thumb, timeout=config.OCR_PAGE_TIMEOUT_S)
            rot = int(re.search(r"Rotate: (\d+)", osd).group(1))
            conf = float(re.search(r"Orientation confidence: ([\d.]+)", osd).group(1))
            if conf >= 2.0:
                return rot % 360
        except Exception:
            pass  # fall through to brute force
    best, best_conf = 0, -1.0
    for rot in (0, 90, 180, 270):
        cand = thumb.rotate(-rot, expand=True)
        c = _mean_conf(_data(cand, 6))
        if c > best_conf + 3:  # prefer 0 unless another angle is clearly better
            best, best_conf = rot, c
    return best


def _lines_from_data(d: dict, scale: float, dx: float = 0, dy: float = 0) -> list[list[Word]]:
    groups: dict[tuple, list[Word]] = {}
    order: list[tuple] = []
    for i, t in enumerate(d["text"]):
        if not t.strip():
            continue
        conf = float(d["conf"][i])
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(
            Word(
                x0=dx + d["left"][i] / scale,
                y0=dy + d["top"][i] / scale,
                x1=dx + (d["left"][i] + d["width"][i]) / scale,
                y1=dy + (d["top"][i] + d["height"][i]) / scale,
                text=t.strip(),
                conf=max(conf, 0.0),
            )
        )
    lines = [sorted(groups[k], key=lambda w: w.x0) for k in order]
    lines.sort(key=lambda ws: (min(w.y0 for w in ws) + max(w.y1 for w in ws)) / 2)
    return lines


def _reread_line(img: Image.Image, words: list[Word]) -> list[Word] | None:
    """Crop one line and OCR it alone at a larger scale."""
    x0 = max(0, min(w.x0 for w in words) - 12)
    y0 = max(0, min(w.y0 for w in words) - 8)
    x1 = min(img.width, max(w.x1 for w in words) + 12)
    y1 = min(img.height, max(w.y1 for w in words) + 8)
    if x1 - x0 < 8 or y1 - y0 < 6:
        return None
    crop = img.crop((int(x0), int(y0), int(x1), int(y1)))
    scale = max(2.0, min(4.0, 120 / max(crop.height, 1)))
    d = _data(_prep(crop, scale), 7)
    lines = _lines_from_data(d, scale, dx=int(x0), dy=int(y0))
    out = [w for ln in lines for w in ln]
    return out or None


def _merge_recall_pass(img: Image.Image, lines: list[list[Word]]) -> list[list[Word]]:
    """Uniform-block mode (psm 6) is best for tables but drops very large titles
    (e.g. "INVOICE QP-2026-031") and some banner text. A sparse-text pass at
    native scale finds those; we add only confident words in places the main
    pass left empty, so nothing is read twice."""
    d = _data(_prep(img, 1.0), 11)
    have = [w for ln in lines for w in ln]

    def covered(w: Word) -> bool:
        # any overlap with a word the main pass already read
        return any(min(h.x1, w.x1) > max(h.x0, w.x0) - 2 and min(h.y1, w.y1) > max(h.y0, w.y0) - 2 for h in have)

    extra = [w for ln in _lines_from_data(d, 1.0) for w in ln if w.conf >= 80 and not covered(w)]
    if not extra:
        return lines
    extra.sort(key=lambda w: (w.yc, w.x0))
    groups: list[list[Word]] = []
    for w in extra:
        if groups:
            g = groups[-1]
            gy0, gy1 = min(x.y0 for x in g), max(x.y1 for x in g)
            if min(gy1, w.y1) - max(gy0, w.y0) >= 0.5 * min(w.h, gy1 - gy0):
                g.append(w)
                continue
        groups.append([w])
    merged = lines + [sorted(g, key=lambda w: w.x0) for g in groups]
    merged.sort(key=lambda ws: (min(w.y0 for w in ws) + max(w.y1 for w in ws)) / 2)
    return merged


def ocr_image(img: Image.Image) -> OcrPage:
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    rot = detect_rotation(img)
    if rot:
        img = img.rotate(-rot, expand=True, fillcolor="white")
    color = img if img.mode == "RGB" else None
    scale = _scale_for(img)
    d = _data(_prep(img, scale), 6)
    lines = _lines_from_data(d, scale)
    lines = _merge_recall_pass(img, lines)

    # Second look at weak lines only (bounded: at most N re-reads per page).
    budget = config.OCR_REREAD_LINES_PER_PAGE
    rereads: dict[int, str] = {}
    for i, ws in enumerate(lines):
        if budget <= 0:
            break
        if min(w.conf for w in ws) >= config.OCR_WORD_REVIEW_CONF:
            continue
        budget -= 1
        alt = _reread_line(img, ws)
        if not alt:
            continue
        old = sum(w.conf for w in ws) / len(ws)
        new = sum(w.conf for w in alt) / len(alt)
        if new >= old + 5 and min(w.conf for w in alt) >= min(w.conf for w in ws):
            rereads[i] = " ".join(w.text for w in ws)
            lines[i] = alt
    if color is not None:
        _mark_ink(color, lines)
        words = [w for ln in lines for w in ln]
        ink_share = sum(1 for w in words if w.ink) / max(1, len(words))
        # pen notes on a printed page: re-read the ink alone. A page written mostly
        # by hand (a register) keeps its first reading, whose table rows are intact.
        if 0 < ink_share < 0.3:
            lines = _reread_ink(color, lines, rereads)
        lines = _drop_overlapping_ink(lines)
    return OcrPage(width=img.width, height=img.height, rotation=rot, lines=lines, image=img, rereads=rereads)


def _drop_overlapping_ink(lines: list[list[Word]]) -> list[list[Word]]:
    """Two readings of the same pen note (e.g. a fragment from the first pass
    and a full re-read) appear as overlapping ink lines; keep the more
    confident one."""
    def box(ln):
        return min(w.x0 for w in ln), min(w.y0 for w in ln), max(w.x1 for w in ln), max(w.y1 for w in ln)

    ink_lines = [i for i, ln in enumerate(lines) if all(w.ink for w in ln)]
    drop = set()
    for i in ink_lines:
        for j in ink_lines:
            if i >= j or i in drop or j in drop:
                continue
            a, b = box(lines[i]), box(lines[j])
            ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
            iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
            small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
            ti = {re.sub(r"\W", "", w.text.lower()) for w in lines[i]}
            tj = {re.sub(r"\W", "", w.text.lower()) for w in lines[j]}
            same_words = {t for t in ti & tj if len(t) >= 3}
            if ix * iy / small > 0.5 and same_words:
                ci = sum(w.conf for w in lines[i]) / len(lines[i]) + len(lines[i])
                cj = sum(w.conf for w in lines[j]) / len(lines[j]) + len(lines[j])
                drop.add(i if ci < cj else j)
    return [ln for k, ln in enumerate(lines) if k not in drop]


def _ink_segments(blue: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Boxes (x0, y0, x1, y1) of runs of blue pen strokes: rows with ink form
    bands, wide horizontal gaps split a band into segments. Filled blue-ish
    areas (printed banners) are dense and skipped; strokes are sparse."""
    ink = blue >= 25
    rows = ink.sum(1)
    bands: list[list[int]] = []
    start = None
    for y, v in enumerate(rows):
        if v > 3 and start is None:
            start = y
        elif v <= 3 and start is not None:
            if y - start > 8:
                if bands and start - bands[-1][1] < 15:
                    bands[-1][1] = y
                else:
                    bands.append([start, y])
            start = None
    segs = []
    for s, e in bands:
        xs = np.where(ink[s:e].sum(0) > 0)[0]
        if not len(xs):
            continue
        st = pv = xs[0]
        for x in list(xs[1:]) + [None]:
            if x is None or x - pv > 60:
                if pv - st >= 20 and ink[s:e, st:pv + 1].mean() <= 0.35:
                    segs.append((int(st), int(s), int(pv), int(e)))
                if x is not None:
                    st = x
            if x is not None:
                pv = x
    return segs


def _reread_ink(rgb: Image.Image, lines: list[list[Word]], rereads: dict[int, str]) -> list[list[Word]]:
    """Pen notes written over printed text confuse a normal OCR pass. For each
    run of blue strokes whose current reading is weak, OCR the ink alone: the
    image is reduced to its 'blueness' (blue minus the larger of red/green), so
    black print and white paper vanish and only the pen remains. The new
    reading replaces the old one only if it is clearly more confident."""
    a = np.asarray(rgb).astype(np.int16)
    blue = (a[..., 2] - np.maximum(a[..., 0], a[..., 1])).clip(0, 255)
    budget = config.OCR_REREAD_LINES_PER_PAGE
    for x0, y0, x1, y1 in _ink_segments(blue):
        if budget <= 0:
            break
        inside = [(i, w) for i, ln in enumerate(lines) for w in ln
                  if w.ink and x0 - 20 <= w.xc <= x1 + 20 and y0 - 15 <= w.yc <= y1 + 15]
        if not inside:
            continue
        old_conf = sum(w.conf for _, w in inside) / len(inside)
        # share of the pen run the current words cover: fragments ("Rechec") read
        # confidently are still an incomplete reading of the note
        covered = sum(w.x1 - w.x0 for _, w in inside) / max(1, x1 - x0)
        if old_conf >= 85 and covered >= 0.7:
            continue
        budget -= 1
        pad = max(10, int(0.3 * (y1 - y0)))
        cy0, cy1 = max(0, y0 - pad), min(rgb.height, y1 + pad)
        cx0, cx1 = max(0, x0 - 20), min(rgb.width, x1 + 20)
        chan = Image.fromarray((255 - np.clip(blue[cy0:cy1, cx0:cx1] * 3, 0, 255)).astype(np.uint8))
        new, new_conf = [], 0.0
        for target in (60, 90):  # pen strokes scaled to 60 or 90 px; keep the surer reading
            sc = min(4.0, max(0.5, target / max(1, y1 - y0)))
            im = ImageOps.expand(ImageOps.autocontrast(
                chan.resize((int(chan.width * sc), int(chan.height * sc)), Image.LANCZOS)), 24, fill=255)
            d = _data(im, 7)
            cand = [Word(cx0 + (d["left"][i] - 24) / sc, cy0 + (d["top"][i] - 24) / sc,
                         cx0 + (d["left"][i] + d["width"][i] - 24) / sc, cy0 + (d["top"][i] + d["height"][i] - 24) / sc,
                         t.strip(), max(float(d["conf"][i]), 0.0), "color")
                    for i, t in enumerate(d["text"]) if t.strip()]
            c = sum(w.conf for w in cand) / len(cand) if cand else 0.0
            if c > new_conf:
                new, new_conf = cand, c
        if not (new_conf >= old_conf + 5 or (covered < 0.7 and new_conf >= 50)):
            continue
        old_text = " ".join(w.text for _, w in inside)
        drop = {id(w) for _, w in inside}
        lines = [[w for w in ln if id(w) not in drop] for ln in lines]
        lines = [ln for ln in lines if ln]
        lines.append(new)
        lines.sort(key=lambda ws: (min(w.y0 for w in ws) + max(w.y1 for w in ws)) / 2)
        rereads[lines.index(new)] = old_text
    return lines


def _mark_ink(rgb: Image.Image, lines: list[list[Word]]) -> None:
    """Tag words written in coloured ink. Printed documents are black/grey;
    pen annotations and handwritten registers are usually blue. This is a
    heuristic cue for "probably handwritten", shown to the reviewer as such."""
    px = rgb.load()
    for ln in lines:
        for w in ln:
            dark = colored = total = 0
            x0, y0 = int(max(0, w.x0)), int(max(0, w.y0))
            x1, y1 = int(min(rgb.width - 1, w.x1)), int(min(rgb.height - 1, w.y1))
            step = max(1, int((x1 - x0) * (y1 - y0) / 4000) or 1)
            for y in range(y0, y1 + 1, max(1, step // 2 or 1)):
                for x in range(x0, x1 + 1, step):
                    r, g, b = px[x, y][:3]
                    total += 1
                    lum = 0.299 * r + 0.587 * g + 0.114 * b
                    if lum < 150:
                        dark += 1
                        # pen blue: clearly blue and not the dark navy of printed banners
                        if b >= 100 and b - r >= 50 and b - g >= 30:
                            colored += 1
            # thin strokes cover a small part of the box; a filled banner covers most of it
            if dark >= 6 and colored / dark > 0.5 and dark / max(total, 1) < 0.6:
                w.ink = "color"
