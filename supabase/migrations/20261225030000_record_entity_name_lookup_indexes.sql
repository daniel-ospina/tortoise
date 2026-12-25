-- ============================================================================
-- Migration 20261225030000: Bounded entity-name lookup indexes + hardened
-- SECURITY DEFINER Object/Subject lookup RPCs (#17300)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- After PR #17136 enabled RLS scoping on `_lookup_entity_ids_by_name_in_record`
-- (`tortoise/sdk.py`), every `create_entity(type="object")` executed:
--   SELECT node_key, name, props FROM public.object
--   WHERE org_id = $1 AND graph_id = $2
--     AND (name = $3 OR canonical_name = $4 OR props->>'canonical_name' = $5)
-- Under `tortoise_record_app` (`NOBYPASSRLS`):
--   * `public.object` has `idx_object_name` on `(org_id, graph_id, name)` only —
--     NO index on `canonical_name`, and `props->>'canonical_name'` is
--     non-LEAKPROOF (`jsonb ->>`). Postgres fell back to scanning all tenant
--     rows and detoasting `props`, breaching MCP's 10s interactive wait bound
--     and failing 100% (0/9 landed) on hosted `api.premiselabs.co`.
--   * `public.subject` has no `canonical_name` column, so its folded name lives
--     in `props ->> 'canonical_name'` — unindexed AND non-LEAKPROOF.
--
-- WHY `pg_catalog.md5(...)` + EXACT EQUALITY RECHECK
-- ==================================================
-- Caller-supplied `canonical_name` values are unbounded (`setdefault` in
-- `tortoise/sdk.py`). Indexing raw `canonical_name` or `props->>'canonical_name'`
-- directly in B-tree fails with PostgreSQL 54000 (index row exceeds 2,704-byte
-- limit) on incompressible values over ~2.7 KB, breaking both migration and
-- `record_projection.replay()`. Indexing fixed-width 32-byte `pg_catalog.md5(...)`
-- keys keeps every B-tree entry bounded while pairing every hash predicate with
-- an exact equality recheck (`= p_folded`) so lookups remain collision-safe.
-- Because `md5(text)` and `jsonb ->>` are non-LEAKPROOF under `NOBYPASSRLS`,
-- both Object and Subject use symmetrical hardened SECURITY DEFINER RPCs.
--
-- DESIGN — FIVE NON-NEGOTIABLE SECURITY INVARIANTS (from #16656)
-- ==============================================================
--   1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
--      (`pg_catalog` FIRST, never `pg_temp`), and
--      `SET plan_cache_mode = force_custom_plan`.
--   2. Zero caller-supplied `org_id` parameter; tenant scope is read strictly
--      from `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
--      and fails closed (`ERRCODE = '42501'`) if NULL or empty.
--   3. `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;`
--      `GRANT EXECUTE ON FUNCTION ... TO tortoise_record_app;`
--   4. Static parameterized SQL only (zero dynamic `EXECUTE`).
--   5. `tortoise/sdk.py` retains a SAVEPOINT-guarded migration-skew fallback
--      ONLY on outer SQLSTATE `42883` naming the missing RPC, never on `42501`
--      or inner PL/pgSQL `42883`.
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

CREATE INDEX IF NOT EXISTS idx_object_canonical_name_md5
    ON public.object (org_id, graph_id, pg_catalog.md5(canonical_name))
    WHERE canonical_name IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_object_props_canonical_name_md5
    ON public.object (org_id, graph_id, pg_catalog.md5(props ->> 'canonical_name'))
    WHERE (props ->> 'canonical_name') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_subject_props_canonical_name_md5
    ON public.subject (org_id, graph_id, pg_catalog.md5(props ->> 'canonical_name'))
    WHERE (props ->> 'canonical_name') IS NOT NULL;

ANALYZE public.object;
ANALYZE public.subject;

CREATE OR REPLACE FUNCTION public.record_object_ids_by_name(
    p_graph_id text,
    p_name     text,
    p_folded   text DEFAULT NULL
)
RETURNS TABLE(
    node_key text,
    name     text,
    props    jsonb
)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id text;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_object_ids_by_name: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_object_ids_by_name: p_graph_id is required';
    END IF;

    RETURN QUERY
    SELECT DISTINCT ON (u.node_key)
        u.node_key,
        u.name,
        u.props
    FROM (
        -- Arm 1: exact Object display name (idx_object_name)
        SELECT o.node_key, o.name, o.props
        FROM public.object AS o
        WHERE p_name IS NOT NULL
          AND p_name <> ''
          AND o.org_id = v_org_id
          AND o.graph_id = p_graph_id
          AND o.name = p_name
        UNION ALL
        -- Arm 2: Object canonical_name column (idx_object_canonical_name_md5 + exact recheck)
        SELECT o.node_key, o.name, o.props
        FROM public.object AS o
        WHERE p_folded IS NOT NULL
          AND p_folded <> ''
          AND o.org_id = v_org_id
          AND o.graph_id = p_graph_id
          AND o.canonical_name IS NOT NULL
          AND pg_catalog.md5(o.canonical_name) = pg_catalog.md5(p_folded)
          AND o.canonical_name = p_folded
        UNION ALL
        -- Arm 3: legacy JSON-only Object props canonical_name (idx_object_props_canonical_name_md5 + exact recheck)
        SELECT o.node_key, o.name, o.props
        FROM public.object AS o
        WHERE p_folded IS NOT NULL
          AND p_folded <> ''
          AND o.org_id = v_org_id
          AND o.graph_id = p_graph_id
          AND (o.props ->> 'canonical_name') IS NOT NULL
          AND pg_catalog.md5(o.props ->> 'canonical_name') = pg_catalog.md5(p_folded)
          AND (o.props ->> 'canonical_name') = p_folded
    ) AS u
    ORDER BY u.node_key ASC;
END $$;

COMMENT ON FUNCTION public.record_object_ids_by_name(text, text, text) IS
    'Hardened SECURITY DEFINER Object name/canonical_name lookup across idx_object_name, idx_object_canonical_name_md5, and idx_object_props_canonical_name_md5 with exact equality rechecks. Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#17300).';

REVOKE ALL ON FUNCTION public.record_object_ids_by_name(text, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_object_ids_by_name(text, text, text)
    TO tortoise_record_app;

CREATE OR REPLACE FUNCTION public.record_subject_ids_by_name(
    p_graph_id text,
    p_name     text,
    p_folded   text DEFAULT NULL
)
RETURNS TABLE(
    node_key text,
    name     text,
    props    jsonb
)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id text;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_subject_ids_by_name: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_subject_ids_by_name: p_graph_id is required';
    END IF;

    RETURN QUERY
    SELECT DISTINCT ON (u.node_key)
        u.node_key,
        u.name,
        u.props
    FROM (
        -- Arm 1: exact Subject display name (idx_subject_name)
        SELECT s.node_key, s.name, s.props
        FROM public.subject AS s
        WHERE p_name IS NOT NULL
          AND p_name <> ''
          AND s.org_id = v_org_id
          AND s.graph_id = p_graph_id
          AND s.name = p_name
        UNION ALL
        -- Arm 2: folded canonical_name in Subject props (idx_subject_props_canonical_name_md5 + exact recheck)
        SELECT s.node_key, s.name, s.props
        FROM public.subject AS s
        WHERE p_folded IS NOT NULL
          AND p_folded <> ''
          AND s.org_id = v_org_id
          AND s.graph_id = p_graph_id
          AND (s.props ->> 'canonical_name') IS NOT NULL
          AND pg_catalog.md5(s.props ->> 'canonical_name') = pg_catalog.md5(p_folded)
          AND (s.props ->> 'canonical_name') = p_folded
    ) AS u
    ORDER BY u.node_key ASC;
END $$;

COMMENT ON FUNCTION public.record_subject_ids_by_name(text, text, text) IS
    'Hardened SECURITY DEFINER Subject name/canonical_name lookup across idx_subject_name and idx_subject_props_canonical_name_md5 with exact equality recheck. Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#17300).';

REVOKE ALL ON FUNCTION public.record_subject_ids_by_name(text, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_subject_ids_by_name(text, text, text)
    TO tortoise_record_app;
