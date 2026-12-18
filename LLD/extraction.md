# Extraction

The code is in `practice_desk/extract/`. The output contract is the extraction JSON in [api.md](api.md#extraction-json-export-contract).

## One pipeline, three kinds of input

Every page becomes a list of **words with boxes and confidences**. Everything after that (layout, tables, fields, checks) is one code path. What differs per input is only where the words come from and how far they are trusted.

| Input | Where words come from | Extra steps | Trust |
|---|---|---|---|
| Clean text PDF page (text layer of at least 40 characters) | PyMuPDF `get_text("words")`: exact text and coordinates, no OCR | none | confidence 100 |
| Dense table (text or scan) | same word source | the layout pass detects the header and assigns each word to a column using gutters between header cells; rows keep the header's column order; summary lines end the table | per cell |
| Scanned page, photo, PNG or JPEG | Tesseract 5 `image_to_data` | orientation (OSD, else try four rotations); upscale towards about 300 dpi; uniform-block pass (psm 6) for tables; sparse-text recall pass for large titles and banners; single-line re-read of weak lines; pen-ink detection; ink-only re-read of pen notes | per word; review and illegible flags |
| Mixed page (text layer plus large pictures) | text layer, and OCR of the picture areas only | words already covered by the text layer are dropped | as above |

**Why one pipeline suits all three.** The decisions that matter (which column a number belongs to, which box a GSTIN sits in, which rows add up to which total) depend on geometry, not on how the words were obtained. Keeping one layout and field pass means:

* a fix for tables helps scans and text PDFs equally;
* the evaluation exercises the same code for all three.

**When the expensive step runs.** OCR runs only for pages without a usable text layer, or for picture areas of mixed pages. The routing decision is recorded per page as `pages[].method`. OCR is bounded:

* a process-wide semaphore limits concurrent pages;
* each Tesseract call has a 60 s timeout;
* at most 25 re-reads per page.

A timeout or a missing binary raises `OcrUnavailable`, which the job runner treats as transient. See [jobs-retries-dedup.md](jobs-retries-dedup.md).

## Layout (`layout.py`)

1. **Lines.**
   * Text layer: words are grouped by vertical overlap.
   * OCR: Tesseract's own line grouping is used, because it copes with skew.
   * A pen note written across a printed line is split into its own line, using the ink colour (see below).
2. **Cells.** A line is split at gaps wider than about one line-height.
3. **Tables.** A table header is a line of at least 3 cells, most of them header words, with at most one numeric cell. The rows below it are lines with at least 2 cells inside the header's span, within about 1.8× the row pitch. A stray OCR fragment between rows does not end the table. A summary line (subtotal, tax, total, "Records x of y") does.
4. **Side-by-side boxes.** A run of lines that share one gutter, such as SUPPLIER | REFERENCE, is read left column first, then right. A label on the left with a plain number on the right ("Net taxable value 232,036.00") is kept as one line.
5. **Sections.** Headings are numbered clauses ("13.", "13.2 …") or short upper-case box titles. Each line carries a section path such as `13. Schedule C … > 13.2 Operative requirement`. Footers ("Page x of y") are marked and excluded from sections.

## Fields (`fields.py`)

* **Parties.**
  * The role comes from the box heading: SUPPLIER/BILLED FROM/FROM → seller; BILL TO/BUYER → buyer; SHIP TO/CONSIGNEE → consignee; REGISTRANT → registrant.
  * Inside a box, `Legal name:`/`Name:` is the name and `Trade name:` an alias. `GSTIN…:` is the GSTIN.
  * A box with no label takes its first plain line as the name.
  * `Manufacturer:` anywhere makes a separate manufacturer party.
  * Inline keys work too: `From:`, `Supplier:`, `Bill to:`.
  * Control copies repeated on later pages add citations; they do not create new parties.
* **GSTIN.**
  * Format is `\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]`.
  * For OCR text only, letters and digits that look alike may be swapped where the format demands it (O→0, S→5 …). The raw reading is kept in `gstin_raw` and an `ocr_value_normalised` review warning is raised.
  * If a later repeated copy reads cleanly, that copy is used (`ocr_value_from_repeat`).
  * A value labelled GSTIN that is not in GSTIN format is kept and marked `gstin_format_valid: false`.
* **Header fields.**
  * Invoice number: `Document no.`/`Invoice No`, or a title like "INVOICE QP-2026-031", or a "NST-441 | 02 DEC 2026 | INR" banner.
  * Date: normalised to ISO when parseable; the raw text is kept.
  * Currency: ISO code, symbol, or a column header ("Rate INR").
  * Each field keeps its page, bbox, anchor line, confidence and source.
* **Line items.**
  * Header cells are mapped to roles: description, sku, hsn, quantity, uom, unit_price, tax_rate, amount (rightmost money column).
  * Quantities like "45 KG" split into quantity and unit.
  * A cell that is empty or unreadable gives `null` and is listed in `missing`. A column the document does not have is listed in `not_on_document`.
* **Totals and reconciliation.**
  * Summary lines are classified as page subtotal, subtotal (including "net taxable"), tax (IGST/CGST/SGST/VAT), charge (handling/freight), discount or total.
  * Checks: rows per page vs page subtotal; all rows vs subtotal; subtotal + taxes + charges − discounts vs total. Without a subtotal, all rows vs total.
  * Any difference over 0.01 becomes a `total_mismatch` error warning with both numbers. The printed value is never changed.

## Review flags: flag, don't guess

| Situation | Representation |
|---|---|
| OCR word confidence < 70 | `low_confidence_text`: region bbox plus the text as read. The line is marked `flagged` |
| Confidence < 40 | `illegible_region`: "not transcribed as fact" |
| Coloured pen ink (blue strokes, thin, not a filled banner) | the line is `handwritten`, with a `handwritten_note` warning carrying the text read and its confidence ("Legible; confirm wording", "Ambiguous" or "Illegible"). Handwritten table rows also get a `handwritten_table` warning to verify counts |
| Quantity or price read with confidence < 85 | if quantity × unit price = amount holds with all three as read, the reading is corroborated (`ocr_corroborated`, info). Otherwise `low_confidence_number` (review) |
| Unparseable number, e.g. "SEA" for "5 EA" | value `null`; `unreadable_value` states the arithmetic hint ("amount ÷ unit price = 5, hint only, not applied") |
| Rotated input | `rotated_input` (info); boxes refer to the upright page, and the page image endpoint serves it upright |

**Ink-only re-read.** A pen note written across printed text confuses a normal OCR pass and comes back in fragments ("Rechec", "k Freigh"). On pages where pen ink is a minority of the words (annotations, not a handwritten register), each run of blue strokes is re-read on its own:

1. The crop is reduced to its *blueness*, blue minus the larger of red and green. This makes black print and white paper vanish.
2. The crop is scaled so the strokes are 60 or 90 px tall, and read as one line.
3. The more confident of the two readings is compared with the old one. It replaces the old one when it is more confident, or when the old one covered less than 70% of the note.

Duplicate partial readings of the same note are then dropped. A handwritten register keeps its first reading, because its table rows are intact there. Each replacement is recorded with the text it replaced.

The pen-ink test is a heuristic: dark pixels that are clearly blue and cover under 60% of the word box. It suits blue-ink annotations and registers. Pencil or black-ink handwriting is not tagged as handwriting; it still gets confidence-based flags.

## Known limits

* Tesseract reads stylised handwriting only partly. In the receiving log several counts are flagged, and two ("29" read as "27", "9" as "7") are misread with high confidence. Handwritten tables therefore always carry a verify-counts warning.
* Tables without a recognisable header row are kept as lines, not cells.
* Multi-line table cells that wrap onto a second line become a separate line.
