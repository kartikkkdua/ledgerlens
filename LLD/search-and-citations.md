# Search, answers, citations and the cache

The code is in `practice_desk/search/`.

## Search units (`index.py`)

Units are small so that a match points at a line or clause. Each unit also carries enough context to explain the match.

| Unit kind | Built from | `text` | `context` | `section` |
|---|---|---|---|---|
| `sentence` | wrapped prose (a clause) | one sentence | the whole clause or paragraph | e.g. `13. Schedule C … > 13.2 Operative requirement` |
| `line` | key-value or short lines (invoice boxes, summary lines) | the line | the box it sits in | the box heading |
| `row` | table rows | `Header: value; Header: value; …` | header plus the rows either side | `Table on page n: header…` |
| `note` | handwritten lines | the line as read | the block | |
| `heading` | a heading on its own | the heading | | |

Every unit stores its page, the boxes of the lines it spans and the line ids. That is the citation.

## Retrieval (`retrieve.py`)

1. **Concepts.**
   * The question is tokenised. Stop words and request words ("cite", "state", "different") are dropped. A few synonyms are added (claim ↔ remedy request, deadline ↔ within days, supplier ↔ seller/billed from).
   * Document-type words ("notice", "agreement", "credit note") are kept with half weight and also recorded as document-type hints. A word in front of one ("service notice") is treated as part of the document's name.
   * For a follow-up in the same chat, the previous question's terms are added at half weight. Follow-ups are recognised by pronouns or comparison words, or by being six words or shorter.
2. **Recall.** FTS5 `MATCH` with an OR of the terms (Porter stemming), joined to `documents.status = 'ready'` and filtered by `firm_id`, `client_id` and an optional document id. Top 300 by `bm25(text 1.0, section 0.3)`.
3. **Re-rank.**
   * Each concept is weighted by `log(1 + N / (1 + df))` over this client's units, so rarer concepts matter more.
   * `coverage` = weighted share of concepts present in the unit; a match only in the section heading counts half.
   * `score = 0.7·coverage + 0.3·bm25_norm + 0.05·(adjacent query bigrams, max 3) + 0.1 if the unit's document type was named`.
   * Identical texts in the same document (control copies, repeated disclaimers) are collapsed, and their pages listed in `also_on_pages`.

**Why it finds the buried clause.** In the 24-page agreement, page 1 says standard-delay requests have 30 days, and the word "deadline" appears in boilerplate on every page. The clause on page 13 matches *temperature*, *controlled*, *delayed*, *remedy request* and *within … days*. Page 1 misses the two rarest concepts, so page 13 wins on coverage. The whole agreement is never used as context; each unit's context is its own clause.

## Answerability: honest "not found" (`answer.py`)

The question is answered from passages only if all of these hold:

* the top unit covers at least 55% of the weighted concepts;
* it contains at least one of the question's most specific concepts (weight ≥ 60% of the maximum);
* there is no blocking unknown term. A term is unknown when it appears nowhere in this client's ready units. One unknown term blocks unless coverage is at least 0.75; two or more always block.

Otherwise the answer is `Not found in the indexed documents.`, with the closest passage shown under "not used" and the reason (for example, "the indexed documents never mention: interest, rate").

## Fact questions: supplier, manufacturer, GSTIN (`facts.py`)

These questions are triggered by supply, manufacture, GSTIN or bill-to wording. They are answered from `parties` and `line_items`, not from free text.

1. **Product phrases.** The question is split on commas, "and" and "or" into product phrases ("steel stock", "timber", "safety shoes").
2. **Match each phrase to bills.**
   * A phrase matches an invoice or credit note when every core word (generic words like "stock" dropped, small synonym table) appears in its line-item descriptions or its seller's name.
   * Bills where at least half the items match are kept. Otherwise the single best match is kept.
   * A phrase that matches no bill is tried against party names. Failing that, it is reported as "Not found in the indexed documents".
3. **Report the parties of each bill.** Seller (name and GSTIN, cited to the seller box), bill-to, and manufacturer (cited to the `Manufacturer:` line). An invoice and a credit note from the same seller are merged.
4. **Resolve the manufacturer's GSTIN.**
   1. A `registrant` whose legal name or trade-name alias equals the manufacturer's name: use its GSTIN, cited to the registration record.
   2. Else, if the manufacturer's legal name equals the seller's: the manufacturer's GSTIN stays *not established*. A note says the bill prints that GSTIN for the seller, which has the same legal name.
   3. Else: GSTIN *not established*. The seller's GSTIN is never reused for the manufacturer, and the note says whose GSTIN the bill shows.
5. **Mark weak readings.** A citation whose value was read by OCR with confidence under 85 is marked `verify: true`. The UI shows it with an "OCR: verify" badge.

## Conflicts and amendments

* **Different periods.** If the top passage states a period ("14 calendar days") and another strong passage states a different one, both are shown under `conflicts`. Each comes with its citation and any precedence wording found in either clause: overrides, supersedes, prevails, notwithstanding, "applies to … only", "does not change or state", "not itself a remedy request".
* **Questions that name documents.** If the question names document types ("does the service notice … or does the agreement …"), `by_document` gives the best passage from each named type, with precedence statements from the same clause.

## Citation mapping

```
search unit ─ page, boxes[]          ─┐
party field ─ citations.name/gstin    ├→ link  #/c/{client}/d/{document}/p/{page}?hl=x0,y0,x1,y1
extraction field / row / warning ─ page, bbox ─┘
```

* Boxes are fractions of the upright page. For pages OCR'd after rotation, the page image endpoint applies the same rotation, so the box lines up.
* The viewer draws the `hl` box on the page image. The transcript tab highlights any line you click. Warnings and line items link to their regions.
* Each citation also carries the exact `anchor` line text, which serves as a text anchor that can be checked even without the image.

## Answer cache (the reused piece of work on the search path)

| Aspect | Rule |
|---|---|
| What is reused | the whole composed answer: facts, ranked evidence, conflicts, by-document passages |
| Key | `sha256(firm_id, client_id, normalised question, document filter, normalised follow-up context, client.index_generation, RETRIEVER_VERSION, ANSWER_VERSION)` |
| Scope | the key starts with firm and client, and the lookup also filters on both columns |
| Size and lifetime | at most `CACHE_MAX_PER_CLIENT` (200) rows per client, least recently used evicted; `CACHE_TTL_S` (600 s) |
| Invalidation | a document becoming ready or being deleted bumps `index_generation`, so every older key misses; rows of older generations are purged on the next write. A changed document filter, follow-up context, retriever version or answer version gives a different key |
| Bypass | `use_cache: false`, or the "bypass answer cache" box in the UI |
| Telling reuse from fresh work | every response has `cache.status` (hit, miss or bypass), `cache.key`, `cache.generation`, `age_s`, `hits` and `timing_ms`. The UI shows them as a badge |
| Not cached | `index_status` (which documents are still processing). It is recomputed on every request, so a cached answer still says which new files are not yet searchable |
| Stale evidence | impossible after a document becomes ready: the generation is in the key. Tested in `test_repeat_query_is_served_from_cache_and_invalidated_by_new_document` and eval check C1 |
