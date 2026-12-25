-- ============================================================================
-- Migration 20261224030000: Entity-name lookup indexes + hardened SECURITY
-- DEFINER Subject lookup RPC (#17300)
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
--     NO index on `canonical_name`, and `props->>'canonical_name'` is redundant
--     (canonical_name is a first-class column since 20261012000002) AND
--     non-LEAKPROOF (`jsonb ->>`). Postgres fell back to scanning all tenant
--     rows and detoasting `props`, breaching MCP's 10s interactive wait bound
--     and failing 100% (0/9 landed) on hosted `api.premiselabs.co`.
--   * `public.subject` has no `canonical_name` column, so its folded name lives
--     in `props ->> 'canonical_name'` — unindexed AND non-LEAKPROOF.
--
-- DESIGN
-- ======
--   1. `idx_object_canonical_name`: pure LEAKPROOF B-tree partial index on
--      `public.object (org_id, graph_id, canonical_name) WHERE canonical_name IS NOT NULL`.
--      Paired with `idx_object_name` and dropping the redundant
--      `props->>'canonical_name'` arm from `sdk.py`, `public.object` lookups run
--      directly as pure LEAKPROOF Bitmap/Index Scans under RLS.
--   2. `idx_subject_props_canonical_name`: partial expression index on
--      `public.subject (org_id, graph_id, (props ->> 'canonical_name'))
--      WHERE (props ->> 'canonical_name') IS NOT NULL`.
--   3. `public.record_subject_ids_by_name(p_graph_id, p_name, p_folded)`:
--      hardened SECURITY DEFINER RPC following all five invariants of
--      `20261217030000_record_lifecycle_events_rls_rpc.sql` so `public.subject`
--      hits both `idx_subject_name` and `idx_subject_props_canonical_name`
--      without pushing non-LEAKPROOF jsonb predicates past RLS.
--
-- Re-apply safe (`CREATE INDEX IF NOT EXISTS`, `CREATE OR REPLACE FUNCTION`,
-- `REVOKE`/`GRANT`).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '60s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_object_canonical_name
    ON public.object (org_id, graph_id, canonical_name)
    WHERE canonical_name IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_subject_props_canonical_name
    ON public.subject (org_id, graph_id, (props ->> 'canonical_name'))
    WHERE (props ->> 'canonical_name') IS NOT NULL;

ANALYZE public.object;
ANALYZE public.subject;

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
        -- Arm 2: folded canonical_name in Subject props (idx_subject_props_canonical_name)
        SELECT s.node_key, s.name, s.props
        FROM public.subject AS s
        WHERE p_folded IS NOT NULL
          AND p_folded <> ''
          AND s.org_id = v_org_id
          AND s.graph_id = p_graph_id
          AND (s.props ->> 'canonical_name') IS NOT NULL
          AND (s.props ->> 'canonical_name') = p_folded
    ) AS u
    ORDER BY u.node_key ASC;
END $$;

COMMENT ON FUNCTION public.record_subject_ids_by_name(text, text, text) IS
    'Hardened SECURITY DEFINER Subject name/canonical_name lookup across idx_subject_name and idx_subject_props_canonical_name. Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#17300).';

REVOKE ALL ON FUNCTION public.record_subject_ids_by_name(text, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_subject_ids_by_name(text, text, text)
    TO tortoise_record_app;
