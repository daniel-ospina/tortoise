-- ============================================================================
-- Migration 20261217010000: Hardened SECURITY DEFINER lexical search RPCs
-- (#16614, Permissions Architecture D5-E / #16597 / PR #16613)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on PostgreSQL 16 (PR #16613, 25,401 rows in public.point: 20,401 in
-- org1 + 5,000 in org2, VACUUM ANALYZE):
--   * `to_tsvector(regconfig, text)`, `ts_match_vq(tsvector, tsquery)` (`@@`),
--     and `jsonb_object_field_text(jsonb, text)` (`->>`) all have
--     `pg_proc.proleakproof = false`.
--   * Because the record tables carry `ENABLE ROW LEVEL SECURITY` and
--     `tortoise_record_app` is `NOBYPASSRLS` (R6 tenancy decision, migration
--     `20261025000001_record_tenancy_role_and_guc.sql`), PostgreSQL's planner
--     (`restriction_is_securely_promotable`) refuses to push non-LEAKPROOF FTS
--     predicates ahead of the RLS security barrier into the GIN indexes
--     (`point_text_fts_15708`, `object_text_fts_15708`, `subject_text_fts_15708`,
--     `event_text_fts_15597`, `source_text_fts_15597`).
--   * Result under `tortoise_record_app`: full per-tenant linear scan via
--     `point_pkey` (`242.794 ms`, 20,400 rows filtered) vs `0.184 ms` on
--     `Bitmap Index Scan on point_text_fts_15708` — a 1,319x regression.
--
-- DESIGN — FIVE NON-NEGOTIABLE SECURITY INVARIANTS
-- ================================================
-- Every lexical search RPC in this migration satisfies all five invariants:
--   1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
--      (`pg_catalog` FIRST, NEVER `pg_temp`).
--   2. ZERO caller-supplied `org_id` parameter. Tenant scope is read strictly
--      from `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
--      and fails closed (`RAISE EXCEPTION ... USING ERRCODE = '42501'`) if NULL
--      or empty — preserving R6 tenancy.
--   3. `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;`
--      `GRANT EXECUTE ON FUNCTION ... TO tortoise_record_app;`
--   4. Static parameterized SQL ONLY (`RETURN QUERY SELECT ...`), zero dynamic
--      SQL construction. Each `WHERE` clause matches its GIN index expression
--      byte-for-byte so PostgreSQL chooses `Bitmap Index Scan` on the FTS GIN
--      index.
--   5. `tortoise/record_lexical.py` retains graceful migration-skew fallback to
--      direct SQL only on `UndefinedFunction` (`42883`), never on `42501`.
--
-- Only metadata in this transaction. No table locks, no scans, re-apply safe.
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
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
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
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    RETURN QUERY
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        CASE
            WHEN v_or_q IS NOT NULL THEN
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
                + pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_or_q
                )::double precision * 0.001::double precision
            ELSE
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
        END AS hit_score
    FROM public.point AS t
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
    LIMIT p_limit;
END $$;

COMMENT ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[]) IS
    'Hardened SECURITY DEFINER lexical search over public.point (point_text_fts_15708). Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16614).';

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
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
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
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    RETURN QUERY
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        CASE
            WHEN v_or_q IS NOT NULL THEN
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                        || ' ' || coalesce(t.canonical_name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
                + pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                        || ' ' || coalesce(t.canonical_name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_or_q
                )::double precision * 0.001::double precision
            ELSE
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                        || ' ' || coalesce(t.canonical_name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
        END AS hit_score
    FROM public.object AS t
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
    LIMIT p_limit;
END $$;

COMMENT ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[]) IS
    'Hardened SECURITY DEFINER lexical search over public.object (object_text_fts_15708). Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[])
    TO tortoise_record_app;

-- ── 3. public.subject (GIN index: subject_text_fts_15708) ───────────────────
CREATE OR REPLACE FUNCTION public.record_lexical_search_subject(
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
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_subject: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_subject: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    RETURN QUERY
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        CASE
            WHEN v_or_q IS NOT NULL THEN
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
                + pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_or_q
                )::double precision * 0.001::double precision
            ELSE
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
        END AS hit_score
    FROM public.subject AS t
    WHERE t.org_id = v_org_id
      AND t.graph_id = p_graph_id
      AND to_tsvector('simple',
              coalesce(t.name, '')
              || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_match_q
      AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
      AND (
          (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
          OR (p_kinds IS NOT NULL AND coalesce(t.subject_kind, 'other') = ANY(p_kinds))
          OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
      )
      AND (p_excluded_kinds IS NULL OR coalesce(t.subject_kind, 'other') <> ALL(p_excluded_kinds))
      AND (
          p_excluded_kind_concept_ids IS NULL
          OR t.kind_concept_id IS NULL
          OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
      )
    ORDER BY
        3 DESC,
        coalesce(t.created_at, '') DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT p_limit;
END $$;

COMMENT ON FUNCTION public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[]) IS
    'Hardened SECURITY DEFINER lexical search over public.subject (subject_text_fts_15708). Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[])
    TO tortoise_record_app;

-- ── 4. public.event (GIN index: event_text_fts_15597) ───────────────────────
CREATE OR REPLACE FUNCTION public.record_lexical_search_event(
    p_graph_id         text,
    p_query            text,
    p_terms            text[],
    p_limit            integer,
    p_excluded_keys    text[] DEFAULT NULL,
    p_kinds            text[] DEFAULT NULL,
    p_kind_concept_ids text[] DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_event: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_event: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    RETURN QUERY
    SELECT
        t.node_key,
        coalesce(t.event_id, t.node_key) AS hit_key,
        CASE
            WHEN v_or_q IS NOT NULL THEN
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.subject, '') || ' ' || coalesce(t.name, '')),
                    v_exact_q
                )::double precision
                + pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.subject, '') || ' ' || coalesce(t.name, '')),
                    v_or_q
                )::double precision * 0.001::double precision
            ELSE
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.subject, '') || ' ' || coalesce(t.name, '')),
                    v_exact_q
                )::double precision
        END AS hit_score
    FROM public.event AS t
    WHERE t.org_id = v_org_id
      AND t.graph_id = p_graph_id
      AND to_tsvector('simple',
              coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) @@ v_match_q
      AND (p_excluded_keys IS NULL OR coalesce(t.event_id, t.node_key) <> ALL(p_excluded_keys))
      AND (
          (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
          OR (p_kinds IS NOT NULL AND t.event_kind = ANY(p_kinds))
          OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
      )
    ORDER BY
        3 DESC,
        CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.captured_at, '') ELSE t.updated_at END DESC,
        coalesce(coalesce(t.event_id, t.node_key), '') DESC,
        t.node_key
    LIMIT p_limit;
END $$;

COMMENT ON FUNCTION public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[]) IS
    'Hardened SECURITY DEFINER lexical search over public.event (event_text_fts_15597). Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[])
    TO tortoise_record_app;

-- ── 5. public.source (GIN index: source_text_fts_15597; source & document) ──
CREATE OR REPLACE FUNCTION public.record_lexical_search_source(
    p_graph_id         text,
    p_query            text,
    p_terms            text[],
    p_limit            integer,
    p_is_document      boolean DEFAULT false,
    p_kinds            text[]  DEFAULT NULL,
    p_kind_concept_ids text[]  DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_source: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_source: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    IF coalesce(p_is_document, false) THEN
        RETURN QUERY
        SELECT
            t.node_key,
            coalesce(t.url, t.node_key) AS hit_key,
            CASE
                WHEN v_or_q IS NOT NULL THEN
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
                    + pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_or_q
                    )::double precision * 0.001::double precision
                ELSE
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
            END AS hit_score
        FROM public.source AS t
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND t.document_kind IS NOT NULL
          AND to_tsvector('simple', coalesce(t._search_text, '')) @@ v_match_q
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.document_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.genre_concept_id = ANY(p_kind_concept_ids))
          )
        ORDER BY
            3 DESC,
            CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
            coalesce(coalesce(t.url, t.node_key), '') DESC,
            t.node_key
        LIMIT p_limit;
    ELSE
        RETURN QUERY
        SELECT
            t.node_key,
            coalesce(t.url, t.node_key) AS hit_key,
            CASE
                WHEN v_or_q IS NOT NULL THEN
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
                    + pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_or_q
                    )::double precision * 0.001::double precision
                ELSE
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
            END AS hit_score
        FROM public.source AS t
        WHERE t.org_id = v_org_id
          AND t.graph_id = p_graph_id
          AND t.document_kind IS NULL
          AND to_tsvector('simple', coalesce(t._search_text, '')) @@ v_match_q
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.source_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
        ORDER BY
            3 DESC,
            CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
            coalesce(coalesce(t.url, t.node_key), '') DESC,
            t.node_key
        LIMIT p_limit;
    END IF;
END $$;

COMMENT ON FUNCTION public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[]) IS
    'Hardened SECURITY DEFINER lexical search over public.source (source_text_fts_15597; serves both source and document via p_is_document). Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16614).';

REVOKE ALL ON FUNCTION public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[])
    TO tortoise_record_app;
