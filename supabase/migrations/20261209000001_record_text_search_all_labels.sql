-- #15597 — the text index MOVES to Postgres: the two labels the first
-- migration (#13103) did not index, and the placement the owner decided.
--
-- WHY THIS MIGRATION EXISTS
-- ========================
-- The owner ruled on 2026-12-07 (`#15597`), verbatim: *"most likely text search
-- needs to move to postgres … generally we only want to do in FalkorDB what
-- justifies paying for FalkorDB (postgres is way way cheaper)."* The gating
-- measurement is `docs/research/2026-12-08-13103-postgres-tokeniser/`: with the
-- SAME tokeniser on both sides the Postgres leg scores **0.9500 recall@3**
-- against the graph's **0.9633** — **−1.33 pts, p = 0.557** on the surface it
-- models — and the "25-point gap" was tokenisation, never the store or the
-- scorer.
--
-- `20261206000001_record_text_search_index.sql` added the GIN expressions for
-- `point`, `object` and `subject` for the FAULT-IN TAIL. That migration's own
-- comment says it is NOT the move ("§6.2's decision (the text index stays in the
-- graph) is UNCHANGED"). It has now moved: `tortoise/graph_text_index.py` stops
-- building the graph's `db.idx.fulltext` indexes on a store that has a record,
-- and `tortoise/search_engine.run_fts_query` asks the record FIRST.
--
-- ⛔ THE GRAPH'S INDEX IS FIVE LABELS, NOT THREE. `_FULLTEXT_INDEX_LABEL_FIELDS`
-- (`tortoise/projection/__init__.py`) declares `Point`, `Event`, `Subject`,
-- `Object`, `Source`. A text surface that drops the graph index for all five and
-- only serves three is a silent capability loss on `:Event` and `:Source` — the
-- exact defect the `#13103` brief records under "What must still be measured".
-- `record_lexical.LABEL_SERVED` now carries all five, and these are the two
-- indexes it needs.
--
-- WHY THESE EXPRESSIONS, EXACTLY
-- ==============================
-- They are BYTE-IDENTICAL to `record_lexical.LABEL_SERVED`'s text expressions.
-- A GIN index built on a different expression is an index the planner will not
-- use, and the read silently degrades to a sequential scan over the tenant's
-- whole population — the failure `tools/vector_parity_13906.py` catches for the
-- dense leg and `tools/fault_in_13103.py` measures for this one.
--
--   event  : `subject` ∪ `name`   — the graph's Event fulltext fields, one-to-one
--   source : `_search_text`       — the graph's Source fulltext field, one-to-one
--
-- ⚠️ `:Source` holds a document node AND a provenance Source behind one label;
-- the discriminator is the REAL COLUMN `document_kind` (not `props`), and the
-- read applies `document_kind IS [NOT] NULL` exactly as the graph branch applies
-- `documentKind IS [NOT] NULL` (D10). The INDEX deliberately does not encode it:
-- one index serves both halves and the predicate filters, which keeps a document
-- search from scanning two indexes.
--
-- ⚠️ `to_tsvector(regconfig, text)` with a LITERAL config is IMMUTABLE and is
-- what makes the expression indexable. `simple` is the one declared setting
-- (`record_lexical.TS_CONFIG`): our corpus is mixed-language and `english` would
-- stem non-English identifiers into collisions the in-graph leg never made.
--
-- `ANALYZE` IS LOAD-BEARING, NOT TIDINESS. Measured in `#13103`'s migration on
-- 30,003 `public.point` rows: index present but NOT analysed = 146.8 ms, worse
-- than no index (139.7 ms), because a stale estimate makes the planner prefer the
-- `(org_id, graph_id)` primary key — which matches the whole tenant and filters
-- all but one row. Analysed: 0.7 ms. Autovacuum would get there eventually; a
-- fresh deployment reads in the window before it does.
--
-- ⛔ `CREATE INDEX` (not `CONCURRENTLY`): the record's migrations are plain
-- additive DDL inside the deployment transaction (the owner's migration-safety
-- ruling at the head of `20261012000003`).
--
-- ⛔ NO RLS POLICY, NO GRANT, NO TABLE — these are expression indexes on tables
-- the tenancy boundary already covers (`20261025000001_record_tenancy_role_and_guc.sql`).
-- An index is not a policy and must not be mistaken for one.

-- ── event: subject ∪ name ──────────────────────────────────────────────────
CREATE INDEX IF NOT EXISTS event_text_fts_15597
    ON public.event
    USING gin (to_tsvector('simple',
        coalesce(subject, '') || ' ' || coalesce(name, '')));

-- ── source: _search_text (both halves; the read applies document_kind) ─────
CREATE INDEX IF NOT EXISTS source_text_fts_15597
    ON public.source
    USING gin (to_tsvector('simple', coalesce(_search_text, '')));

ANALYZE public.event;
ANALYZE public.source;
