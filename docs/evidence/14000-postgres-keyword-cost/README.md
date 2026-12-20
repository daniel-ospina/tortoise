---
title: "#14000 — Postgres BM25 keyword leg: label matrix, switch posture, fallback, and cost per GB"
type: evidence
domain: platform
doc_status: live
created: 2026-12-18
subjects.team: epistemic-team
aboutSubjects: Postgres BM25, ParadeDB pg_search, tsvector keyword leg, identifier tokenisation, storage cost
aboutObjects: "#14000, #12298, #12360, #12368, #15597, #2952, product/pricing.json, SEARCH-ARCHITECTURE.md §6.2"
---

# `#14000` — Postgres keyword leg: cost per GB, label matrix, switch and fallback

**Question:** what does the searchable text corpus cost per GB when the keyword
leg is served from Postgres instead of FalkorDB, which labels are served from
Postgres, what is the default engine, and what happens when ParadeDB
`pg_search` is absent?

## 0. Verdict

- **Cost:** `product/pricing.json` prices `graph_storage` at **$100.00 per GB-month**
  and `postgres_storage` at **$0.50 per GB-month** — a **200.00×** ratio. Serving
  the same searchable text from Postgres saves **$99.50 per GB-month** of
  searchable text.
- **Default posture:** `TORTOISE_RECORD_LEXICAL_ENGINE` defaults to **`tsvector`**
  (built-in Postgres GIN + `ts_rank_cd`, no extension, no preload, no worker,
  no AGPL). Deployments without ParadeDB stay byte-identical and safe.
- **Opt-in BM25:** `TORTOISE_RECORD_LEXICAL_ENGINE=pg_search` uses ParadeDB's
  BM25 leg (`@@@` + `paradedb.score`) over the optional indexes in
  `supabase/optional/pg_search_bm25_indexes.sql` — **not** a migration.
- **Declared fallback (#2952):** if `pg_search` is unavailable (PG `42883`,
  `42704`, `42703`, `0A000`, … missing extension/index/operator/function, or
  the `XX000` `pg_search: could not determine the index to use for this query`
  panic when pg_search is installed without the optional BM25 indexes), the
  leg falls back to `tsvector` and records
  `reason = "pg_search_unavailable_fallback_tsvector"` with
  `mechanism = "tsvector_fallback"` on the leg trace (`status_trace`) — it never
  silently pretends BM25 ran. Tenant/permission refusals (`42501`) and unrelated
  `XX000` errors fail closed.
- **Identifiers:** the shipped leg reaches the five-row `#8933`/`#12298`
  identifier fixture **5/5**, reusing the already-shipped
  `tortoise.sparse.underscore_run_terms` (`#12360`) and identifier alias/phrase
  (`#8933`) seams.

## 1. Label matrix — who answers the keyword leg

| label | served from Postgres (record lexical leg) | searchable fields / record column | graph-only? |
|---|---|---|---|
| `point` | **yes** | `content` ∪ `search_keys` ∪ `quote` ∪ `props->>'_aliasText'` | no |
| `object` | **yes** | `name` ∪ `title` ∪ `canonical_name` ∪ `props->>'_aliasText'` | no |
| `subject` | **yes** | `name` ∪ `props->>'_aliasText'` | no |
| `event` | **yes** | `subject` ∪ `name` | no |
| `source` | **yes** | `_search_text` where `document_kind IS NULL` | no |
| `document` | **yes** | `_search_text` where `document_kind IS NOT NULL` | no |
| `operator` | **no — graph-only** | structural `label CONTAINS` over epistemic scalars the record refuses as columns (`LABEL_NOT_SERVED`) | **yes** |

Both engines honour the same tenant scope (`app.current_org_id` GUC from
`scope_connection` plus explicit `t.org_id` / `t.graph_id` predicates), the same
`excluded_statuses` / `kinds` / `kind_concept_ids` filters, the D10
source/document partition, and the same recency/id tie order.

## 2. Measured bytes of the searchable-text corpus

Measured below means computed directly from committed corpora in this repo
(UTF-8 bytes of the searchable text only). Derived means scaled from those
measurements or taken from a prior committed artifact and labelled as such.

| corpus | rows | measured searchable text bytes | average per row | source |
|---|---:|---:|---:|---|
| `#12298` M3 name population | 300 names | **4,550 B** | 15.17 B | `docs/research/2026-11-13-12298-m3-fts-leg/population.json` |
| `#15597` Point population | 300 texts | **352,660 B** | 1,175.53 B | `docs/research/2026-12-09-15597-text-move/population-point.json` |

The **same searchable text** is stored on both sides (the record is the source
of truth; the graph is a derived projection), so the comparison isolates where
the bytes are priced, not a different corpus.

**Derived context from the committed `#13099` artifact (2,000-document corpus,
not re-measured here):** `tg_docs` total **7,577,600 B**, of which the ParadeDB
BM25 index is **3,129,344 B**, the `tsvector` GIN index (`simple`) **73,728 B**,
the primary key **81,920 B**, leaving **4,292,608 B** heap. The graph's
`used_memory` for the same content plus embeddings was **7.73 MiB ≈ 8,105,492 B**
(the difference includes vector properties and graph indices). Those are
**derived/prior-artifact** figures; they are included as context for store
overhead, while the per-GB table below prices measured searchable-text bytes.

## 3. Cost per GB of searchable text

Rates are read from `product/pricing.json` (`billing.storage.dimensions`) where
`bytes_per_gb = 1,000,000,000` (decimal GB, the file's own definition):

| dimension | rate | cost of the 300-Point corpus (352,660 B) | cost of 1 GB of searchable text |
|---|---:|---:|---:|
| `graph_storage` (hot capacity) | **$100.00 / GB-month** | **$0.0352660** | **$100.00** |
| `postgres_storage` (stored data) | **$0.50 / GB-month** | **$0.000176330** | **$0.50** |
| **difference** | **200.00×** | **$0.035089670** | **$99.50 saved / GB-month** |

Derived population scale: at the measured average of **1,175.53 B** of Point
searchable text per row, **1 GB of searchable text ≈ 850,678 Point rows**
(|1,000,000,000 ÷ 1,175.53|). The `#12298` names corpus scales the same way
(4,550 B → $0.000455 on graph vs $0.000002275 on Postgres).

## 4. Switch posture and fallback behaviour

| setting | behaviour |
|---|---|
| unset / blank / invalid | `tsvector` (fail safe; invalid logs a warning) |
| `TORTOISE_RECORD_LEXICAL_ENGINE=tsvector` | built-in `ts_rank_cd` + GIN, byte-identical to `#15597` |
| `TORTOISE_RECORD_LEXICAL_ENGINE=pg_search` | ParadeDB BM25 (`t.node_key @@@ paradedb.parse(..., lenient => true)`, `paradedb.score(t.node_key)`) over `supabase/optional/pg_search_bm25_indexes.sql` |
| `pg_search` missing (`42883` / `42704` / `42703` / `0A000` / missing function, or `XX000` missing-index panic) | rollback/reopen, run `tsvector`, append `reason = "pg_search_unavailable_fallback_tsvector"` + `mechanism = "tsvector_fallback"` to `status_trace` |
| `42501` (tenant GUC / permission refusal) or unrelated `XX000` | fail closed as `RecordTextError`; never falls back |

The fallback entry is additive on the existing `fts` leg trace and does not
claim BM25 ran (`#2952`); if `tsvector` itself also fails, the existing
`RecordTextError` / `record_text_declined` path falls through to the graph leg.

## 5. Reproducing the measurement

```bash
uv run python - <<'PY'
import json
p = json.load(open("docs/research/2026-12-09-15597-text-move/population-point.json"))
b = sum(len(r["text"].encode("utf-8")) for r in p)
print(len(p), b, b / len(p))
PY
```

Identifier fixture (PostgreSQL 16 `simple` tsvector on the shipped leg):
`tools/m3_fts_leg_recall.py::FIXTURES` — 5/5 reachable; pinned by
`tests/test_14000_postgres_bm25.py::test_identifier_fixture_passes_5_of_5_on_live_shipped_leg`
(live Postgres 16) and `::test_identifier_fixture_is_carried_by_the_shipped_statement`
(the statement's bound terms).
