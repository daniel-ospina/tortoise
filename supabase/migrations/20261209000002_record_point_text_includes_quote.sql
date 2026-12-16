-- #15597 review P1 — the record's `:Point` text must hold `quote`, or moving the
-- index off the graph silently loses a capability `#11682` added on purpose.
--
-- WHY THIS MIGRATION EXISTS
-- =========================
-- `20261206000001_record_text_search_index.sql` built the `:Point` GIN index on
-- `content ∪ search_keys`. The graph's `:Point` fulltext index is
-- `sparse.POINT_INDEX_TEXT_FIELDS` = (`content`, `search_keys`, `quote`) — the
-- verbatim source text `#11682` persisted as its own field. While the record leg
-- was a fault-in TAIL over a graph index that still carried `quote`, the omission
-- cost nothing visible. Since `#15597` the record ANSWERS FIRST and the graph
-- index is retired on a store whose reader is armed, so an expression without
-- `quote` is a real capability loss: a point findable by its own source text
-- stops being findable at all.
--
-- ⚠️ The committed measurement could not see it, and that is why it shipped:
-- `tools/pg_text_parity_15597.py`'s `:Point` population is prose harvested from
-- capture turns, so every measured row has an EMPTY `quote`. The `:Point` row of
-- `docs/research/2026-12-09-15597-text-move/artifact.json` is therefore a lower
-- bound that does not exercise the field — declared in that directory's README,
-- and pinned instead by `tests/test_13103_fault_in.py`'s field-parity assertion
-- (the index expression is asserted equal to `record_lexical.LABEL_SERVED`, which
-- names `quote`).
--
-- WHY A FORWARD MIGRATION AND NOT AN EDIT TO THE OLD ONE
-- =====================================================
-- `20261206000001` has shipped; a deployment may already have run it, and a
-- mutated migration is a migration that never runs again. So the old index is
-- DROPPED and a new one built on the full expression. Both are plain additive DDL
-- inside the deployment transaction (the owner's migration-safety ruling at the
-- head of `20261012000003`), and the drop exists because two GIN indexes over
-- near-identical expressions would both be maintained on every write.
--
-- ⛔ THE EXPRESSION IS BYTE-IDENTICAL to `record_lexical.LABEL_SERVED["point"]`
-- (asserted by `tests/test_13103_fault_in.py`). An index built on a different
-- expression is an index the planner will not use, and the read silently becomes
-- a sequential scan over the tenant's whole population — measured at 30,003 rows:
-- 139.7 ms without the index usable vs 0.7 ms with it.
--
-- ⛔ NO RLS POLICY, NO GRANT, NO TABLE — an index is not a policy and must not be
-- mistaken for one; the tenancy boundary is unchanged.

DROP INDEX IF EXISTS public.point_text_fts_13103;

CREATE INDEX IF NOT EXISTS point_text_fts_15597
    ON public.point
    USING gin (to_tsvector('simple',
        coalesce(content, '') || ' ' || coalesce(search_keys, '')
        || ' ' || coalesce(quote, '')));

-- `ANALYZE` is LOAD-BEARING, not tidiness (see `20261206000001`): with the index
-- present but the table unanalysed the planner costs the GIN scan high and
-- prefers the tenant-key index — 146.8 ms, SLOWER than having no index at all.
ANALYZE public.point;
