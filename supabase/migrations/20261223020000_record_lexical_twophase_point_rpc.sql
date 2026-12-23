-- ============================================================================
-- Migration 20261223020000: Two-phase pairwise-AND + single-LATERAL scoring
-- for hardened lexical search RPCs (`record_lexical_search_point`,
-- `record_lexical_search_object`)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on live-v4 (public.point = 3.17 GB / 338k rows):
--   * `record_lexical_search_point` (from 20261217010000) OR'd every query term
--     together (`v_exact_q || v_or_q`), matching ~56,258 rows/query on average
--     (`point_text_fts_15708`: 842.9M tuples / 14,983 scans) whenever a prompt
--     contained any common domain word (e.g. "data", "zero").
--   * It then fetched ~460 MB of heap/TOAST pages and recomputed
--     `to_tsvector('simple', ...)` TWICE per row for `ts_rank_cd`, taking
--     10,922-11,144 ms and hitting `QueryCanceled` (`record_text_declined`) on
--     virtually every conversational search.
--
-- DESIGN — PRESERVES ALL FIVE #16614 SECURITY INVARIANTS + EXACT SCORE PARITY
-- ===========================================================================
-- 1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`,
--    `SET plan_cache_mode = force_custom_plan`.
-- 2. Zero caller-supplied `org_id` parameter; strict fail-closed `42501` check
--    on `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`.
-- 3. `REVOKE ALL FROM PUBLIC, anon, authenticated`; `GRANT EXECUTE TO
--    tortoise_record_app`.
-- 4. Static parameterized SQL only, byte-for-byte GIN expression parity
--    (`point_text_fts_15708`, `object_text_fts_15708`), exact score formula
--    (`ts_rank_cd(tsv, v_exact_q) + ts_rank_cd(tsv, v_or_q) * 0.001`), and
--    exact `ORDER BY` tie-break tail.
-- 5. Two-phase execution for multi-term queries (>= 2 valid terms):
--    - Phase 1: match `v_exact_q || v_pair_q` (all pairwise intersections of
--      the first 6 valid terms, at most 15 pairs) and evaluate `to_tsvector`
--      ONCE per surviving row via `CROSS JOIN LATERAL`. Measured on live-v4:
--      64-343 ms (32x-170x faster) with 57-120 multi-term hits on 6/6 real
--      conversational prompts. When Phase 1 fills `p_limit` rows, Phase 2 is
--      skipped completely.
--    - Phase 2 (runs whenever Phase 1 returned `< p_limit` rows): fills the
--      remaining `p_limit - v_rows` slots via single-term OR excluding Phase 1
--      `node_key`s, inside a bounded `MATERIALIZED` CTE (`LIMIT 1500`). This
--      preserves single-term rare matches (e.g. a domain noun paired with
--      common words that matched a different doc in Phase 1) while capping
--      worst-case common-term scans; on tenants with >1,500 single-term hits
--      the 1,500-row cap is an intentional latency-bounded scan-order sample
--      whose top `p_limit - v_rows` rows are deterministically ordered by
--      `(score DESC, recency DESC, id DESC)`.
--
-- Metadata-only function replacement. No table locks, no scans, re-apply safe.
-- ============================================================================
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

-- ── 1. public.point (GIN index: point_text_fts_15708) ───────────────────────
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
    v_match_q    tsquery;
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
            IF pg_catalog.numnode(v_exact_q) > 0 THEN
                v_match_q := v_exact_q || v_pair_q;
            ELSE
                v_match_q := v_pair_q;
            END IF;
        ELSIF v_or_q IS NOT NULL THEN
            v_match_q := CASE WHEN pg_catalog.numnode(v_exact_q) > 0 THEN v_exact_q || v_or_q ELSE v_or_q END;
        ELSE
            v_match_q := v_exact_q;
        END IF;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    -- Phase 1: exact + pairwise-AND GIN match with single LATERAL to_tsvector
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
            SELECT to_tsvector('simple',
                coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                || ' ' || coalesce(t.quote, '')
                || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
        ) AS v
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                  || ' ' || coalesce(t.quote, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_match_q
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

    IF v_rows >= p_limit OR v_or_q IS NULL OR v_n_valid < 2 THEN
        RETURN;
    END IF;

    -- Phase 2: bounded single-term OR backfill for remaining (p_limit - v_rows)
    -- slots so rare single-term matches survive even when Phase 1 found fewer
    -- than p_limit pairwise matches.
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.id,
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
        SELECT to_tsvector('simple',
            coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
            || ' ' || coalesce(t.quote, '')
            || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT (p_limit - v_rows);
END $$;

COMMENT ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[]) IS
    'Hardened SECURITY DEFINER two-phase lexical search over public.point (point_text_fts_15708). Pairwise-AND Phase 1 + bounded OR Phase 2 backfill when Phase 1 returns < p_limit, with single LATERAL to_tsvector; tenant scope strictly from app.current_org_id (fail-closed 42501); tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    TO tortoise_record_app;

-- ── 2. public.object (GIN index: object_text_fts_15708) ─────────────────────
CREATE OR REPLACE FUNCTION public.record_lexical_search_object(
    p_graph_id                  text,
    p_query                     text,
    p_terms                     text[],
    p_limit                     integer,
    p_excluded_keys             text[] DEFAULT NULL,
    p_kinds                     text[] DEFAULT NULL,
    p_kind_concept_ids          text[] DEFAULT NULL,
    p_excluded_kinds            text[] DEFAULT NULL,
    p_excluded_kind_concept_ids text[] DEFAULT NULL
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
    v_match_q    tsquery;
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
        RAISE EXCEPTION 'record_lexical_search_object: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_object: p_graph_id is required';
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
            IF pg_catalog.numnode(v_exact_q) > 0 THEN
                v_match_q := v_exact_q || v_pair_q;
            ELSE
                v_match_q := v_pair_q;
            END IF;
        ELSIF v_or_q IS NOT NULL THEN
            v_match_q := CASE WHEN pg_catalog.numnode(v_exact_q) > 0 THEN v_exact_q || v_or_q ELSE v_or_q END;
        ELSE
            v_match_q := v_exact_q;
        END IF;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    -- Phase 1: exact + pairwise-AND GIN match with single LATERAL to_tsvector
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
        FROM public.object AS t
        CROSS JOIN LATERAL (
            SELECT to_tsvector('simple',
                coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                || ' ' || coalesce(t.canonical_name, '')
                || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
        ) AS v
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                  || ' ' || coalesce(t.canonical_name, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_match_q
          AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND coalesce(t.object_kind, 'other') = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
          AND (p_excluded_kinds IS NULL OR coalesce(t.object_kind, 'other') <> ALL(p_excluded_kinds))
          AND (
              p_excluded_kind_concept_ids IS NULL
              OR t.kind_concept_id IS NULL
              OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
          )
        ORDER BY
            3 DESC,
            coalesce(t.created_at, '') DESC,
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

    IF v_rows >= p_limit OR v_or_q IS NULL OR v_n_valid < 2 THEN
        RETURN;
    END IF;

    -- Phase 2: bounded single-term OR backfill for remaining (p_limit - v_rows) slots
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.id,
            t.name,
            t.title,
            t.canonical_name,
            t.props,
            t.created_at
        FROM public.object AS t
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                  || ' ' || coalesce(t.canonical_name, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_or_q
          AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
          AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND coalesce(t.object_kind, 'other') = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
          AND (p_excluded_kinds IS NULL OR coalesce(t.object_kind, 'other') <> ALL(p_excluded_kinds))
          AND (
              p_excluded_kind_concept_ids IS NULL
              OR t.kind_concept_id IS NULL
              OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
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
        SELECT to_tsvector('simple',
            coalesce(t.name, '') || ' ' || coalesce(t.title, '')
            || ' ' || coalesce(t.canonical_name, '')
            || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        coalesce(t.created_at, '') DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT (p_limit - v_rows);
END $$;

COMMENT ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[]) IS
    'Hardened SECURITY DEFINER two-phase lexical search over public.object (object_text_fts_15708). Pairwise-AND Phase 1 + bounded OR Phase 2 backfill when Phase 1 returns < p_limit, with single LATERAL to_tsvector; tenant scope strictly from app.current_org_id (fail-closed 42501); tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[])
    TO tortoise_record_app;
