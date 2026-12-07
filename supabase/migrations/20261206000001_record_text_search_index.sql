-- #13103 — the GIN indexes the record-served LEXICAL set read needs.
--
-- WHY THIS MIGRATION EXISTS
-- ==========================
-- `docs/architecture/SEARCH-ARCHITECTURE.md` §9.1 records that a bounded
-- residency window makes a demoted node UNFINDABLE by search, because the text
-- leg is `db.idx.fulltext` and "the index cannot mint an id for a node it does
-- not index". §9.1 names three routes out; the only one that is a build rather
-- than a reopen is *"every demoted answer is labelled with a reason and repaired
-- from the record, which needs a record-served set read the record does not
-- have."*
--
-- `tortoise/record_lexical.py` is that set read. It answers with Postgres's
-- built-in `ts_rank_cd`, which `#13099` measured on our committed corpus as
-- within noise of the in-graph leg at the head and SIGNIFICANTLY AHEAD at depth
-- (+9.23 nDCG@100 [+6.68, +11.85], +13.58 recall@100 [+10.46, +16.78]) — the
-- relevant half for a TAIL that only fills what the graph could not answer.
-- `#13099` §6 measured the index: Postgres built-in `tsvector` + GIN, **64 KB**
-- on a 2,000-document corpus against ParadeDB's 3.13 MB, no extension, no
-- preload, no background worker, no AGPL.
--
-- ⛔ THIS IS NOT THE TEXT INDEX MOVING. `SEARCH-ARCHITECTURE.md` §6.2's decision
-- (the text index stays in the graph) is UNCHANGED and nothing here touches the
-- graph. These indexes are on POSTGRES, they are used only by the fault-in tail,
-- and the graph's `db.idx.fulltext` leg remains the primary lexical leg. Moving
-- the index is `#13082` phase 2's reopen, argued on `#4051` — not a migration's
-- call and not this lane's.
--
-- ⛔ AND IT IS NOT THE 1.585 s RESTORE. `#13103`'s body prices a restore as
-- 0.03 s with the index dropped against 1.585 s with the fulltext index kept,
-- "and that one blocks other tenants". Both are costs of putting a node BACK
-- into the graph. The fault-in leg restores nothing — it answers from the record
-- and returns — so the graph's index is never rebuilt on a search path and the
-- tenant-blocking arm cannot be reached from here.
--
-- WHY EXPRESSION INDEXES AND NOT A GENERATED COLUMN
-- =================================================
-- A generated `tsvector` column would be a new COLUMN on `public.point` /
-- `public.object` / `public.subject`, which the record writer's column contract
-- (`record_projection`) would then have to know about, and which the props
-- refusals (`chk_point_props_no_derived` and its siblings) deliberate over
-- (§2.6). An expression index buys the same plan with no schema change and no
-- new bindable surface.
--
-- ⛔ THE EXPRESSION MUST BE BYTE-IDENTICAL TO `record_lexical.LABEL_SERVED`'s text
-- expression, or the planner will not use the index and the read silently
-- degrades to a sequential scan over the tenant's whole population — the exact
-- failure `tools/vector_parity_13906.py` was written to catch for the dense leg.
-- `record_lexical.py` states the same expression in Python; the two are asserted
-- equal by `tests/test_13103_fault_in.py`, so an edit to one that forgets the
-- other reds rather than quietly costing a seq scan.
--
-- `to_tsvector(regconfig, text)` with a LITERAL config is IMMUTABLE, which is
-- what makes it indexable at all. `coalesce` is immutable. The configuration is
-- `simple` — one declared setting, no per-customer tuning (`#13099` §6) — chosen
-- because our corpus is mixed-language and `english` would stem non-English
-- identifiers into collisions the in-graph leg does not make.
--
-- ⚠️ `CREATE INDEX` (not `CONCURRENTLY`): the record's migrations are plain
-- additive DDL run inside the deployment's transaction, per the owner's
-- migration-safety ruling recorded at the head of `20261012000003`. On the
-- dogfood tenant's 231,543 points this is a one-off build; the measured corpus
-- figure is 64 KB of index for 2,000 documents.
--
-- ⛔ NO RLS POLICY, NO GRANT, NO TABLE: this file adds two indexes per table and
-- nothing else. The tenancy boundary (`20261025000001_record_tenancy_role_and_guc.sql`)
-- already covers these tables, and the read door sets the tenant GUC
-- (`record_projection.TENANT_GUC_SQL`) before every statement — an index is not a
-- policy and must not be mistaken for one.

-- ── point: content ∪ search_keys ───────────────────────────────────────────
-- `search_keys` is TEXT, not jsonb, since `20261102000002` — the producers emit
-- the graph's flat space-joined STRING, which is exactly what a tsvector wants.
CREATE INDEX IF NOT EXISTS point_text_fts_13103
    ON public.point
    USING gin (to_tsvector('simple',
        coalesce(content, '') || ' ' || coalesce(search_keys, '')));

-- ── object: name ∪ title ∪ canonical_name ──────────────────────────────────
-- `name` is the contract key and `canonical_name` its normalised sibling (#9881
-- moved the KEY to `id`; it did not remove either text column).
CREATE INDEX IF NOT EXISTS object_text_fts_13103
    ON public.object
    USING gin (to_tsvector('simple',
        coalesce(name, '') || ' ' || coalesce(title, '')
        || ' ' || coalesce(canonical_name, '')));

-- ── subject: name ──────────────────────────────────────────────────────────
-- ⚠️ `subject` has NO `canonical_name` (measured on the real schema: its columns are
-- `name`, `subject_kind`, `superseded_by`, `superseded_at`). An index whose
-- expression names a column the table does not have fails the migration rather
-- than degrading — which is the right failure — but it must be right here.
CREATE INDEX IF NOT EXISTS subject_text_fts_13103
    ON public.subject
    USING gin (to_tsvector('simple', coalesce(name, '')));

-- ── ANALYZE, and it is LOAD-BEARING rather than tidiness ──────────────────
--
-- MEASURED on 30,003 `public.point` rows, one tenant, one query
-- (`'zanzibari dhow nungwi'`, 1 matching row, warm connection pool):
--
--   | plan                                     |      time |
--   |------------------------------------------|-----------|
--   | no index                                 | 139.7 ms  |
--   | index present, tables NOT analysed        | 146.8 ms  |  ⛔
--   | index present, tables analysed            |  0.7 ms   |
--
-- ⇒ **the index without statistics is SLOWER THAN NO INDEX.** With stale
-- statistics the planner costs the GIN bitmap scan at 2159 and prefers the
-- primary-key index on `(org_id, graph_id)` — which matches every row of the
-- tenant and filters 30,001 of them — so the read pays a sequential scan WHILE
-- HOLDING the index it should have used. `CREATE INDEX` does not make that
-- planner's estimate honest; `ANALYZE` does. Left to autovacuum the read is
-- 200× slower until the first autoanalyze, which is exactly the window a fresh
-- deployment reads in.
--
-- The read stays bounded either way (the leg is budget-bound and declines rather
-- than hanging), but a 140 ms tail on a 500 ms read is a tail that eats the
-- read. So the statistics are built here, once, with the index.
ANALYZE public.point;
ANALYZE public.object;
ANALYZE public.subject;
