-- ============================================================================
-- Migration 20261225040000: Bounded point-dedup lookup indexes + hardened
-- SECURITY DEFINER Point dedup RPC (#17371)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- After #17114 (`9a1c40d5c1`) added `TortoiseSDK._resolve_record_dedup_hit`
-- (`tortoise/sdk.py`), point writes with an EP write hook or question-evidence
-- writer executed direct queries against `public.point` (~3.17 GB, ~331.5k live
-- rows on prod):
--   * Key arm:
--       WHERE org_id = $1 AND graph_id = $2 AND point_kind = $3
--         AND jsonb_typeof(props->'key') = 'string'
--         AND (props->>'key' = ANY($4) OR btrim(props->>'key', $5) = ANY($4))
--         AND (is_operator IS NULL OR is_operator = false)
--         AND (op_type IS NULL OR is_operator = false)
--   * Content arm:
--       WHERE org_id = $1 AND graph_id = $2 AND point_kind = $3
--         AND content = $4
--         AND (is_operator IS NULL OR is_operator = false)
--         AND (op_type IS NULL OR is_operator = false)
-- Under `tortoise_record_app` (`NOBYPASSRLS`):
--   * `public.point` had NO index on `point_kind`, `content`, `md5(content)`,
--     or `props->>'key'`.
--   * `pg_catalog.md5(...)`, `jsonb_typeof`, `jsonb ->>`, and `btrim` are
--     non-LEAKPROOF under `NOBYPASSRLS`, so PostgreSQL fell back to scanning
--     the 3.17 GB table (observed live taking 12.2s+ per query under
--     `IO: DataFileRead` / `IPC: BufferIo`, driving 43.3s pgvector
--     `QueryCanceled`, `Vector circuit breaker OPEN`, and wait-bound 504s).
--
-- WHY `pg_catalog.md5(...)` + EXACT EQUALITY RECHECK
-- ==================================================
-- Both `props->>'key'` and `content` are unbounded user/agent strings. Direct
-- B-tree indexes fail with PostgreSQL 54000 (index row exceeds 2,704-byte
-- limit) on incompressible values over ~2.7 KB. Fixed-width 32-byte
-- `pg_catalog.md5(...)` keys stay bounded while exact equality rechecks keep
-- dedup collision-safe. Using `pg_catalog.btrim(props ->> 'key', E' \t\n\x0b\f\r')`
-- matches the engine's exact 6-char ASCII `_KEY_INDEX_TRIM_SET` while keeping
-- non-ASCII spaces (such as NBSP `\u00a0`) distinct. Note `\x0b`, NOT `\v`:
-- PostgreSQL's `E'...'` lexer treats `\v` as literal `'v'`.
--
-- DESIGN — FIVE NON-NEGOTIABLE SECURITY INVARIANTS (from #16656 / #17300)
-- =======================================================================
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
SET LOCAL statement_timeout = '15min';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_point_dedup_key_md5
    ON public.point (
        org_id,
        graph_id,
        point_kind,
        pg_catalog.md5(pg_catalog.btrim(props ->> 'key', E' \t\n\x0b\f\r'))
    )
    WHERE pg_catalog.jsonb_typeof(props -> 'key') = 'string'
      AND (is_operator IS NULL OR is_operator = false)
      AND (op_type IS NULL OR is_operator = false);

CREATE INDEX IF NOT EXISTS idx_point_dedup_content_md5
    ON public.point (
        org_id,
        graph_id,
        point_kind,
        pg_catalog.md5(content)
    )
    WHERE content IS NOT NULL
      AND (is_operator IS NULL OR is_operator = false)
      AND (op_type IS NULL OR is_operator = false);

ANALYZE public.point;

CREATE OR REPLACE FUNCTION public.record_point_dedup_hit(
    p_graph_id    text,
    p_point_kind  text,
    p_content     text,
    p_key_trimmed text    DEFAULT NULL,
    p_key_only    boolean DEFAULT false
)
RETURNS TABLE(node_key text)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id text;
    v_hit    text;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_point_dedup_hit: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_point_dedup_hit: p_graph_id is required';
    END IF;
    IF p_point_kind IS NULL OR p_point_kind = '' THEN
        RAISE EXCEPTION 'record_point_dedup_hit: p_point_kind is required';
    END IF;

    -- Arm 1: key-first dedup (idx_point_dedup_key_md5 + exact ASCII-trimmed recheck)
    IF p_key_trimmed IS NOT NULL AND p_key_trimmed <> '' THEN
        SELECT p.node_key
        INTO v_hit
        FROM public.point AS p
        WHERE p.org_id = v_org_id
          AND p.graph_id = p_graph_id
          AND p.point_kind = p_point_kind
          AND pg_catalog.jsonb_typeof(p.props -> 'key') = 'string'
          AND pg_catalog.md5(pg_catalog.btrim(p.props ->> 'key', E' \t\n\x0b\f\r'))
              = pg_catalog.md5(p_key_trimmed)
          AND pg_catalog.btrim(p.props ->> 'key', E' \t\n\x0b\f\r') = p_key_trimmed
          AND (p.is_operator IS NULL OR p.is_operator = false)
          AND (p.op_type IS NULL OR p.is_operator = false)
        ORDER BY p.node_key ASC
        LIMIT 1;
        IF v_hit IS NOT NULL THEN
            RETURN QUERY SELECT v_hit;
            RETURN;
        END IF;
    END IF;

    -- Arm 2: content dedup (idx_point_dedup_content_md5 + exact equality recheck)
    IF NOT COALESCE(p_key_only, false) AND p_content IS NOT NULL THEN
        SELECT p.node_key
        INTO v_hit
        FROM public.point AS p
        WHERE p.org_id = v_org_id
          AND p.graph_id = p_graph_id
          AND p.point_kind = p_point_kind
          AND p.content IS NOT NULL
          AND pg_catalog.md5(p.content) = pg_catalog.md5(p_content)
          AND p.content = p_content
          AND (p.is_operator IS NULL OR p.is_operator = false)
          AND (p.op_type IS NULL OR p.is_operator = false)
        ORDER BY p.node_key ASC
        LIMIT 1;
        IF v_hit IS NOT NULL THEN
            RETURN QUERY SELECT v_hit;
        END IF;
    END IF;
END $$;

COMMENT ON FUNCTION public.record_point_dedup_hit(text, text, text, text, boolean) IS
    'Hardened SECURITY DEFINER Point dedup lookup across idx_point_dedup_key_md5 and idx_point_dedup_content_md5 with exact equality rechecks. Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#17371).';

REVOKE ALL ON FUNCTION public.record_point_dedup_hit(text, text, text, text, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_point_dedup_hit(text, text, text, text, boolean)
    TO tortoise_record_app;
