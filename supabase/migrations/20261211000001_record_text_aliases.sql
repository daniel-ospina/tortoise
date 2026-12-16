-- #15708 — the record's text expressions must hold `_aliasText`, or a user-forced
-- merge's preserved wording is unsearchable on the leg that ANSWERS.
--
-- WHY THIS MIGRATION EXISTS
-- =========================
-- `#15708` persists the wording a user merged away as an explicit alias on the
-- survivor (`aliases[]` on `Object`/`Subject`/`Point`, plus the derived flat
-- `_aliasText` mirror RediSearch can index). `record_lexical.LABEL_SERVED` is the
-- SQL expression the record-backed text leg reads, and since `#15597` the record
-- ANSWERS FIRST while the graph's fulltext index is RETIRED on a store that has a
-- reader — so a field the graph declared and the record expression omits is a
-- capability the record silently does not have. Without this migration the alias
-- would exist, be exact-lookup addressable, and be invisible to full-text search:
-- exactly the "exists but is unreachable" shape `#14922` measured at T-alias
-- 0.000.
--
-- WHY A FORWARD MIGRATION AND NOT AN EDIT TO THE OLD ONES
-- ======================================================
-- `20261206000001`, `20261209000001` and `20261209000002` have shipped; a mutated
-- migration is a migration that never runs again. The old indexes are DROPPED and
-- new ones built on the full expressions (two GIN indexes over near-identical
-- expressions would both be maintained on every write). Plain additive DDL inside
-- the deployment transaction.
--
-- ⛔ THE EXPRESSIONS ARE BYTE-IDENTICAL to `record_lexical.LABEL_SERVED`
-- (`tests/test_13103_fault_in.py` asserts the equality). An index built on a
-- different expression is an index the planner will not use, and the read
-- silently becomes a sequential scan over the tenant's whole population.
--
-- ⚠️ `_aliasText` is a PROPERTY, not a real column: it rides `props` (the JSONB
-- record of the node's own properties), so the expression is
-- `props->>'_aliasText'`. `coalesce` keeps a node with no aliases contributing
-- nothing, which is the pre-#15708 corpus text exactly.
--
-- ⛔ NO RLS POLICY, NO GRANT, NO TABLE — an index is not a policy and must not be
-- mistaken for one; the tenancy boundary is unchanged.

-- ── point: content ∪ search_keys ∪ quote ∪ _aliasText ─────────────────────
DROP INDEX IF EXISTS public.point_text_fts_15597;

CREATE INDEX IF NOT EXISTS point_text_fts_15708
    ON public.point
    USING gin (to_tsvector('simple',
        coalesce(content, '') || ' ' || coalesce(search_keys, '')
        || ' ' || coalesce(quote, '')
        || ' ' || coalesce(props->>'_aliasText', '')));

-- ── object: name ∪ title ∪ canonical_name ∪ _aliasText ────────────────────
DROP INDEX IF EXISTS public.object_text_fts_13103;

CREATE INDEX IF NOT EXISTS object_text_fts_15708
    ON public.object
    USING gin (to_tsvector('simple',
        coalesce(name, '') || ' ' || coalesce(title, '')
        || ' ' || coalesce(canonical_name, '')
        || ' ' || coalesce(props->>'_aliasText', '')));

-- ── subject: name ∪ _aliasText ────────────────────────────────────────────
-- ⚠️ `public.subject` has NO `canonical_name` column (its columns are `name`,
-- `subject_kind`, `superseded_by`, `superseded_at`). Naming a column the table
-- does not have fails the migration rather than degrading — which is the right
-- failure — but it must be right here.
DROP INDEX IF EXISTS public.subject_text_fts_13103;

CREATE INDEX IF NOT EXISTS subject_text_fts_15708
    ON public.subject
    USING gin (to_tsvector('simple',
        coalesce(name, '') || ' ' || coalesce(props->>'_aliasText', '')));

-- `ANALYZE` is LOAD-BEARING, not tidiness (measured in `20261206000001`): with
-- the index present but the table unanalysed the planner costs the GIN scan high
-- and prefers the tenant-key index — SLOWER than having no index at all.
ANALYZE public.point;
ANALYZE public.object;
ANALYZE public.subject;
