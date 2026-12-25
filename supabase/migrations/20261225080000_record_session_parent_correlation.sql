-- ============================================================================
-- Migration 20261225080000: Bounded parent-session correlation indexes +
-- hardened SECURITY DEFINER `record_child_sessions_by_parent` RPC (#17224)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Multi-turn agent harnesses (e.g. T3 Antigravity and T3 Codex) capture each
-- completed turn as its own immutable `public.session` row (to avoid
-- `session_existed` extraction skips on later turns) and record the parent
-- conversation id in `public.session.props->>'source'` (e.g.
-- `t3-antigravity-<cid>`, `t3-codex-<sid>`) or `props->>'parent_session_id'`.
-- Meanwhile `public.memory_injection_events.session_id` records the live
-- conversation id `<cid>`.
--
-- Without an index + RPC, correlating injection events to per-turn captured
-- transcripts under `tortoise_record_app` (`NOBYPASSRLS`) would Seq Scan
-- `public.session` (`jsonb ->>` is non-LEAKPROOF).
--
-- DESIGN — FIVE NON-NEGOTIABLE SECURITY INVARIANTS (from #16656 / #17300)
-- ========================================================================
--   1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
--      (`pg_catalog` FIRST, never `pg_temp`), and
--      `SET plan_cache_mode = force_custom_plan`.
--   2. Zero caller-supplied `org_id` parameter; tenant scope is read strictly
--      from `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
--      and fails closed (`ERRCODE = '42501'`) if NULL or empty.
--   3. `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;`
--      `GRANT EXECUTE ON FUNCTION ... TO tortoise_record_app;`
--   4. Static parameterized SQL only (zero dynamic `EXECUTE`).
--   5. Fixed-width `pg_catalog.md5(...)` B-tree keys paired with exact
--      equality recheck (no 54000 B-tree overflow on long values, collision-
--      safe).
--
-- Re-apply safe (`CREATE INDEX IF NOT EXISTS`, `CREATE OR REPLACE FUNCTION`,
-- `REVOKE`/`GRANT`).
-- ============================================================================
SET LOCAL lock_timeout = '15s';
SET LOCAL statement_timeout = '10min';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_session_props_source_md5
    ON public.session (org_id, graph_id, pg_catalog.md5(props ->> 'source'))
    WHERE (props ->> 'source') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_session_props_parent_md5
    ON public.session (org_id, graph_id, pg_catalog.md5(props ->> 'parent_session_id'))
    WHERE (props ->> 'parent_session_id') IS NOT NULL;

ANALYZE public.session;

CREATE OR REPLACE FUNCTION public.record_child_sessions_by_parent(
    p_graph_id  text,
    p_parent_id text,
    p_sources   text[] DEFAULT NULL,
    p_limit     integer DEFAULT 200
)
RETURNS TABLE(
    session_id text,
    created_at text
)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id        text;
    v_limit         integer;
    v_parent_md5    text;
    v_source_hashes text[];
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_child_sessions_by_parent: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_child_sessions_by_parent: p_graph_id is required';
    END IF;
    IF p_parent_id IS NULL OR pg_catalog.btrim(p_parent_id) = '' THEN
        RETURN;
    END IF;
    v_limit := GREATEST(1, LEAST(COALESCE(p_limit, 200), 500));
    v_parent_md5 := pg_catalog.md5(p_parent_id);

    IF p_sources IS NOT NULL AND pg_catalog.array_length(p_sources, 1) > 0 THEN
        SELECT pg_catalog.array_agg(pg_catalog.md5(src))
        INTO v_source_hashes
        FROM pg_catalog.unnest(p_sources) AS src
        WHERE src IS NOT NULL AND src <> '';
    END IF;

    RETURN QUERY
    WITH matched AS (
        SELECT s.id, s.created_at
        FROM public.session AS s
        WHERE s.org_id = v_org_id
          AND s.graph_id = p_graph_id
          AND v_source_hashes IS NOT NULL
          AND (s.props ->> 'source') IS NOT NULL
          AND pg_catalog.md5(s.props ->> 'source') = ANY(v_source_hashes)
          AND (s.props ->> 'source') = ANY(p_sources)
        UNION
        SELECT s.id, s.created_at
        FROM public.session AS s
        WHERE s.org_id = v_org_id
          AND s.graph_id = p_graph_id
          AND (s.props ->> 'parent_session_id') IS NOT NULL
          AND pg_catalog.md5(s.props ->> 'parent_session_id') = v_parent_md5
          AND (s.props ->> 'parent_session_id') = p_parent_id
    ),
    bounded AS (
        -- The NEWEST `v_limit` children (a long conversation must not lose its
        -- recent turns), re-ordered ascending for chronological stitching.
        SELECT m.id, m.created_at
        FROM matched AS m
        ORDER BY m.created_at DESC NULLS FIRST, m.id DESC
        LIMIT v_limit
    )
    SELECT b.id AS session_id, b.created_at
    FROM bounded AS b
    ORDER BY b.created_at ASC NULLS LAST, b.id ASC;
END;
$$;

REVOKE ALL ON FUNCTION public.record_child_sessions_by_parent(text, text, text[], integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_child_sessions_by_parent(text, text, text[], integer)
    TO tortoise_record_app;

COMMENT ON FUNCTION public.record_child_sessions_by_parent(text, text, text[], integer) IS
    'Hardened SECURITY DEFINER lookup of per-turn child sessions by parent conversation id (props->>source or props->>parent_session_id) using bounded md5 B-tree indexes + exact equality recheck; tenant scope strictly from app.current_org_id (fail-closed 42501); tortoise_record_app EXECUTE only (#17224).';
