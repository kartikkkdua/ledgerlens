# Practice Desk: low-level design

| Document | Covers |
|---|---|
| [api.md](api.md) | Every HTTP endpoint, with request, response and error codes |
| [data-model.md](data-model.md) | Tables, keys and indexes, plus an ER diagram |
| [access-control.md](access-control.md) | Roles, the access check behind every route, and the 403 vs 404 rule |
| [jobs-retries-dedup.md](jobs-retries-dedup.md) | Job states, claiming and fairness, retry limits, deduplication, what survives a restart |
| [extraction.md](extraction.md) | Per-page routing, the OCR path, layout, fields, review flags, and the JSON output contract |
| [search-and-citations.md](search-and-citations.md) | Search units, ranking, answerability, conflicts, citation mapping, and the cache |
| [upload-to-search-sequence.md](upload-to-search-sequence.md) | Sequence diagram from upload to a cited answer |

Code map: `practice_desk/` holds the following modules.

| Module | Contents |
|---|---|
| `api.py` | routes |
| `auth.py` | sessions and access checks |
| `ingest.py` | the upload path |
| `worker.py` | jobs |
| `extract/` | `sources`, `ocr`, `layout`, `fields`, `pipeline` |
| `search/` | `index`, `retrieve`, `facts`, `answer` |
| `db.py` | schema |
| `seed.py` | demo data |
