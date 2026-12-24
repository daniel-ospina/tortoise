-- ============================================================================
-- Migration 20261224000000: Bounded Phase 1B pairwise-AND in
-- `record_lexical_search_point` (#17222)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on live-v4 (`public.point` = 327,200 rows, `search_tsv` mostly
-- unbackfilled):
--   - `['permissions', 'architecture']` (2 terms, 1 pair):          217.1 ms
--   - `['decide', 'permissions', 'architecture']` (3 terms, 3 pairs): 2,179.8 ms
--   - 7-term natural question (up to 15 pairs):                     29,499.7 ms
--
-- In `20261223030000`, Phase 2 capped single-term OR candidates at `LIMIT 1500`
-- before `ts_rank_cd`, whereas Phase 1 had NO candidate cap. Under `'simple'`
-- config, 3-6 pairwise-AND terms (especially common words like `decide`, `work`,
-- `tortoise`) match thousands of rows, forcing de-TOAST + `to_tsvector` +
-- `ts_rank_cd` over every matching row before `ORDER BY 3 DESC LIMIT p_limit`.
--
-- DESIGN — 3-PHASE BOUNDED RANKING, ZERO #16614 PARITY LOSS
-- =========================================================
-- 1. Phase 1A (Exact-AND first): runs `v_exact_q` (all query terms ANDed) first
--    without candidate truncation, guaranteeing high-ranked exact matches are
--    never dropped by a cap (#16614 exact-match parity).
-- 2. Phase 1B (Bounded Pairwise-AND): only when `v_rows < p_limit` and
--    `v_pair_q IS NOT NULL` (`v_n_valid >= 2`), materializes at most `1500`
--    unseen pairwise-AND candidates (`WITH cand AS MATERIALIZED (... LIMIT 1500)`)
--    before `ts_rank_cd` scoring.
-- 3. Phase 2 (Bounded Single-Term OR): only when `v_rows < p_limit` and
--    `v_or_q IS NOT NULL`, materializes at most `1500` unseen single-term OR
--    candidates before `ts_rank_cd` scoring (also handles the rare case where
--    `v_exact_q` has 0 nodes and `v_n_valid = 1`).
--
-- All five #16614 invariants preserved: SECURITY DEFINER, STABLE,
-- `SET search_path = pg_catalog, public`, `SET plan_cache_mode = force_custom_plan`,
-- strict `app.current_org_id` (42501), `REVOKE`/`GRANT` to `tortoise_record_app`,
-- exact `point_text_fts_15708` GIN predicate, and identical score + ORDER BY.
--
-- Function-only replacement. Re-apply safe.
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION public.record_lexical_search_point(
    p_graph_id             text,
    p_query                text,
    p_terms                text[],
    p_limit                integer,
    p_excluded_statuses    text[]  DEFAULT NULL,
    p_exclude_outdated     boolean DEFAULT true,
    p_exclude_terminal_pos boolean DEFAULT true,
    p_kinds                text[]  DEFAULT NULL,
    p_kind_concept_ids     text[]  DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id     text;
    v_exact_q    tsquery;
    v_or_q       tsquery;
    v_pair_q     tsquery;
    v_term       text;
    v_term_q     tsquery;
    v_valid_qs   tsquery[] := ARRAY[]::tsquery[];
    v_n_valid    integer   := 0;
    v_cap        integer   := 0;
    v_i          integer;
    v_j          integer;
    v_pair_term  tsquery;
    v_rows       integer   := 0;
    v_seen_keys  text[]    := ARRAY[]::text[];
    v_rec        record;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_point: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_point: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_term_q IS NOT NULL AND pg_catalog.numnode(v_term_q) > 0 THEN
                v_valid_qs := pg_catalog.array_append(v_valid_qs, v_term_q);
                IF v_or_q IS NULL THEN
                    v_or_q := v_term_q;
                ELSE
                    v_or_q := v_or_q || v_term_q;
                END IF;
            END IF;
        END LOOP;
        v_n_valid := coalesce(pg_catalog.array_length(v_valid_qs, 1), 0);
        IF v_n_valid >= 2 THEN
            v_cap := LEAST(v_n_valid, 6);
            FOR v_i IN 1 .. v_cap - 1 LOOP
                FOR v_j IN v_i + 1 .. v_cap LOOP
                    v_pair_term := v_valid_qs[v_i] && v_valid_qs[v_j];
                    IF v_pair_q IS NULL THEN
                        v_pair_q := v_pair_term;
                    ELSE
                        v_pair_q := v_pair_q || v_pair_term;
                    END IF;
                END LOOP;
            END LOOP;
        END IF;
    ELSE
        v_or_q := NULL;
        v_pair_q := NULL;
    END IF;

    -- Phase 1A: Exact all-term AND match first (selective; guarantees exact
    -- matches are never truncated by any pairwise/OR candidate cap).
    IF v_exact_q IS NOT NULL AND pg_catalog.numnode(v_exact_q) > 0 THEN
        FOR v_rec IN
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                CASE
                    WHEN v_or_q IS NOT NULL THEN
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                        + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                    ELSE
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                END AS r_score
            FROM public.point AS t
            CROSS JOIN LATERAL (
                SELECT coalesce(
                    t.search_tsv,
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', ''))
                ) AS tsv
            ) AS v
            WHERE t.org_id = v_org_id
              AND t.graph_id = p_graph_id
              AND to_tsvector('simple',
                      coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                      || ' ' || coalesce(t.quote, '')
                      || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_exact_q
              AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
              AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
              AND (
                  NOT coalesce(p_exclude_terminal_pos, false)
                  OR NOT (
                      coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                      OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
                  )
              )
              AND (
                  (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                  OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
                  OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
              )
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT p_limit
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit THEN
        RETURN;
    END IF;

    -- Phase 1B: Bounded pairwise-AND candidates (capped at 1500 before scoring
    -- so multi-term natural prompts cannot de-TOAST/rank tens of thousands of
    -- unbackfilled rows under 'simple' config — #17222).
    IF v_pair_q IS NOT NULL THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.id,
                    t.search_tsv,
                    t.content,
                    t.search_keys,
                    t.quote,
                    t.props,
                    t.updated_at,
                    t.created_at
                FROM public.point AS t
                WHERE t.org_id = v_org_id
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                          || ' ' || coalesce(t.quote, '')
                          || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_pair_q
                  AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
                  AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
                  AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
                  AND (
                      NOT coalesce(p_exclude_terminal_pos, false)
                      OR NOT (
                          coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                          OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
                      )
                  )
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                LIMIT 1500
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                (
                    pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                    + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                ) AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT coalesce(
                    t.search_tsv,
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', ''))
                ) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT (p_limit - v_rows)
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit OR v_or_q IS NULL THEN
        RETURN;
    END IF;

    -- Phase 2: Bounded single-term OR backfill for remaining (p_limit - v_rows)
    -- slots (also serves the single-valid-term case when v_exact_q is empty).
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.id,
            t.search_tsv,
            t.content,
            t.search_keys,
            t.quote,
            t.props,
            t.updated_at,
            t.created_at
        FROM public.point AS t
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                  || ' ' || coalesce(t.quote, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_or_q
          AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
          AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
          AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
          AND (
              NOT coalesce(p_exclude_terminal_pos, false)
              OR NOT (
                  coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                  OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
              )
          )
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
        LIMIT 1500
    )
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        (
            pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
            + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
        ) AS hit_score
    FROM cand AS t
    CROSS JOIN LATERAL (
        SELECT coalesce(
            t.search_tsv,
            to_tsvector('simple',
                coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                || ' ' || coalesce(t.quote, '')
                || ' ' || coalesce(t.props->>'_aliasText', ''))
        ) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT (p_limit - v_rows);
END $$;

COMMENT ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[]) IS
    'Hardened SECURITY DEFINER three-phase lexical search over public.point (point_text_fts_15708): Phase 1A exact-AND -> Phase 1B bounded pairwise-AND (LIMIT 1500) -> Phase 2 bounded single-term OR (LIMIT 1500), reading precomputed search_tsv via coalesce(...); tenant scope strictly from app.current_org_id (fail-closed 42501); tortoise_record_app EXECUTE only (#16614, #17222).';

REVOKE ALL ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    TO tortoise_record_app;
