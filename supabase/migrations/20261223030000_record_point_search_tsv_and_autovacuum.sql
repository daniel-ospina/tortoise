-- ============================================================================
-- Migration 20261223030000: Stored `search_tsv` column + maintenance trigger
-- + autovacuum visibility-map tuning on `public.point`
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on live-v4 (`public.point` = 3.17 GB / 338,499 rows, 256 MB
-- shared_buffers):
--   1. After 20261223020000 (two-phase pairwise-AND + single-LATERAL scoring),
--      `record_lexical_search_point` dropped from 11,144 ms to 57-164 ms, but
--      each candidate row in Phase 1 and Phase 2 still de-TOASTed and
--      re-tokenized `content || search_keys || quote || props->>'_aliasText'`
--      with `to_tsvector('simple', ...)` at query time. On cold buffers or
--      multi-hundred-row pairwise candidate sets, that per-row re-tokenization
--      could still push near the ~333 ms per-call Postgres budget.
--   2. `idx_point_vector_coverage` (`20261223010000`) dropped
--      `_record_vector_count()` on `public.point` from 5,103 ms (Seq Scan) to
--      ~365 ms (Parallel Index Only Scan), with 10,836 heap fetches because
--      PostgreSQL's default `autovacuum_vacuum_scale_factor = 0.20` lets up to
--      ~68,000 dead tuples accumulate before refreshing the visibility map.
--
-- DESIGN — ZERO TABLE REWRITE, ZERO DOWNTIME, ALL FIVE #16614 INVARIANTS KEPT
-- ===========================================================================
-- 1. `ALTER TABLE public.point ADD COLUMN IF NOT EXISTS search_tsv tsvector;`
--    (nullable, no default) is strictly O(1) metadata-only in PostgreSQL 11+
--    (unlike `GENERATED ALWAYS ... STORED`, which would rewrite 3.17 GB under
--    an ACCESS EXCLUSIVE lock).
-- 2. `trg_point_maintain_search_tsv` (`BEFORE INSERT OR UPDATE OF content,
--    search_keys, quote, props`) synchronously keeps `search_tsv` identical to
--    the `point_text_fts_15708` GIN expression on all new writes and edits,
--    without firing on backfill-only `UPDATE public.point SET search_tsv = ...`.
-- 3. `record_lexical_search_point` keeps the exact `point_text_fts_15708` GIN
--    `WHERE` predicate (zero extra GIN index storage) and replaces the
--    `CROSS JOIN LATERAL` scoring input with `coalesce(t.search_tsv,
--    to_tsvector('simple', ...))` in BOTH Phase 1 and Phase 2, so unbackfilled
--    rows fall back transparently while backfilled rows skip de-TOAST +
--    re-tokenization completely. Existing rows are backfilled online in small
--    batches by `tools/backfill_point_search_tsv.py`.
-- 4. Table-level autovacuum tuning (`autovacuum_vacuum_scale_factor = 0.02`,
--    `autovacuum_analyze_scale_factor = 0.01`) keeps `public.point`'s
--    visibility map continuously fresh so `idx_point_vector_coverage` stays
--    an all-visible Index-Only Scan (<20 ms).
--
-- Metadata-only DDL + trigger + function replacement. Re-apply safe.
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

-- ── 1. Keep `public.point` visibility map & planner stats fresh ───────────────
ALTER TABLE public.point SET (
    autovacuum_vacuum_scale_factor = 0.02,
    autovacuum_analyze_scale_factor = 0.01
);

-- ── 2. Metadata-only stored tsvector column + write-time maintenance trigger ─
ALTER TABLE public.point
    ADD COLUMN IF NOT EXISTS search_tsv tsvector;

COMMENT ON COLUMN public.point.search_tsv IS
    'Precomputed simple-config tsvector matching point_text_fts_15708. Maintained by trg_point_maintain_search_tsv on INSERT/UPDATE of content, search_keys, quote, props and backfilled online by tools/backfill_point_search_tsv.py; never bound by Python journal projection.';

CREATE OR REPLACE FUNCTION public.record_point_maintain_search_tsv()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $$
BEGIN
    NEW.search_tsv := pg_catalog.to_tsvector(
        'simple'::pg_catalog.regconfig,
        coalesce(NEW.content, '') || ' ' || coalesce(NEW.search_keys, '')
        || ' ' || coalesce(NEW.quote, '')
        || ' ' || coalesce(NEW.props->>'_aliasText', '')
    );
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_point_maintain_search_tsv ON public.point;
CREATE TRIGGER trg_point_maintain_search_tsv
    BEFORE INSERT OR UPDATE OF content, search_keys, quote, props
    ON public.point
    FOR EACH ROW
    EXECUTE FUNCTION public.record_point_maintain_search_tsv();

-- ── 3. Hardened `record_lexical_search_point` reading `coalesce(search_tsv)` ─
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

    -- Phase 1: exact + pairwise-AND GIN match with precomputed `search_tsv`
    -- (falling back to single LATERAL `to_tsvector` only for unbackfilled rows).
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
    -- slots, reading precomputed `search_tsv` when present.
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
    'Hardened SECURITY DEFINER two-phase lexical search over public.point (point_text_fts_15708). Reads precomputed search_tsv via coalesce(t.search_tsv, to_tsvector(...)) in Phase 1 + bounded Phase 2 backfill when Phase 1 returns < p_limit; tenant scope strictly from app.current_org_id (fail-closed 42501); tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[])
    TO tortoise_record_app;
