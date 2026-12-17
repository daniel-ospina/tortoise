-- ============================================================================
-- Migration 20261217030000: Partial targetObjectId index + hardened SECURITY
-- DEFINER batch lifecycle events RPC (#16656, mirrors #16614 / PR #16620)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on production (public.journal_event: 1.84M rows / ~5 GB):
--   * All five jsonb operators (`jsonb_typeof`, `->`, `->>`, `?|`, `@>`) have
--     `pg_proc.proleakproof = false`.
--   * Because `public.journal_event` carries `ENABLE ROW LEVEL SECURITY` and
--     `tortoise_record_app` is `NOBYPASSRLS` (R6 tenancy decision, migration
--     `20261025000001_record_tenancy_role_and_guc.sql`), PostgreSQL's planner
--     refuses to push non-LEAKPROOF jsonb predicates ahead of the RLS security
--     barrier into the partial indexes (`idx_journal_event_lifecycle_target_id`,
--     `idx_journal_event_recorded_object`,
--     `idx_journal_event_recorded_about_entities`,
--     `idx_journal_event_recorded_about_entities_camel`).
--   * In addition, Arm 4 (`targetObjectId`, #16224) lacked a partial index on
--     `public.journal_event`, forcing a full scan even without the RLS barrier.
--   * Result under `tortoise_record_app`: Parallel Seq Scan over 1.84M rows
--     (~660 MB disk reads, 5.06-5.57 s per `_lifecycle_events` call).
--
-- DESIGN — FIVE NON-NEGOTIABLE SECURITY INVARIANTS
-- ================================================
--   1. `SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public`
--      (`pg_catalog` FIRST, NEVER `pg_temp`) and
--      `SET plan_cache_mode = force_custom_plan`.
--   2. ZERO caller-supplied `org_id` parameter. Tenant scope is read strictly
--      from `NULLIF(pg_catalog.current_setting('app.current_org_id', true), '')`
--      and fails closed (`RAISE EXCEPTION ... USING ERRCODE = '42501'`) if NULL
--      or empty — preserving R6 tenancy.
--   3. `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;`
--      `GRANT EXECUTE ON FUNCTION ... TO tortoise_record_app;`
--   4. Static parameterized SQL ONLY (`RETURN QUERY SELECT ...`), zero dynamic
--      SQL construction. Each of the five UNION ALL arms matches its partial
--      index predicate and expression byte-for-byte so PostgreSQL chooses
--      Index Scan / Bitmap Index Scan across every arm (zero Seq Scan).
--   5. `tortoise/cache_projection.py::_lifecycle_events` retains graceful
--      migration-skew fallback to direct SQL ONLY on `UndefinedFunction`
--      (`42883` naming `record_lifecycle_events_for_batch`), never on `42501`,
--      using a `SAVEPOINT` to keep caller-owned transactions intact.
--
-- Re-apply safe (`CREATE INDEX IF NOT EXISTS` + `CREATE OR REPLACE FUNCTION` +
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

-- ── 1. Missing partial index for Arm 4 (`targetObjectId`, #16224) ────────────
-- Matches `_LIFECYCLE_EVENTS_FOR_BATCH_SQL` Arm 4 and the unwrapped expression
-- convention established by `20261216030001_record_journal_recorded_indexes.sql`.
CREATE INDEX IF NOT EXISTS idx_journal_event_recorded_target_object_id
  ON public.journal_event (org_id, graph_id, (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) ->> 'targetObjectId'))
  WHERE event_type = 'EventRecorded' AND (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) ->> 'targetObjectId') IS NOT NULL;

ANALYZE public.journal_event;

-- ── 2. Hardened SECURITY DEFINER batch lifecycle events RPC ──────────────────
CREATE OR REPLACE FUNCTION public.record_lifecycle_events_for_batch(
    p_graph_id text,
    p_names    text[],
    p_ids      text[],
    p_limit    integer DEFAULT NULL
)
RETURNS TABLE(
    seq                  bigint,
    event_type           text,
    event_kind           text,
    object_name          text,
    target_object_id     text,
    about_entities       jsonb,
    about_entities_camel jsonb,
    label                text,
    node_id              text,
    restatus_status      text,
    birth_status         text
)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id text;
    v_names  text[];
    v_ids    text[];
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lifecycle_events_for_batch: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lifecycle_events_for_batch: p_graph_id is required';
    END IF;
    IF p_limit IS NOT NULL AND p_limit <= 0 THEN
        RETURN;
    END IF;

    v_names := COALESCE(p_names, ARRAY[]::text[]);
    v_ids   := COALESCE(p_ids, ARRAY[]::text[]);
    IF pg_catalog.cardinality(v_names) = 0 AND pg_catalog.cardinality(v_ids) = 0 THEN
        RETURN;
    END IF;

    RETURN QUERY
    SELECT DISTINCT ON (u.seq)
        u.seq,
        u.event_type,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'eventKind' AS event_kind,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'object' AS object_name,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'targetObjectId' AS target_object_id,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) -> 'about_entities' AS about_entities,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) -> 'aboutEntities' AS about_entities_camel,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'label' AS label,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'id' AS node_id,
        COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) -> 'state' ->> 'status' AS restatus_status,
        CASE
            WHEN jsonb_typeof(COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) -> 'status') = 'string'
            THEN COALESCE(CASE WHEN jsonb_typeof(u.payload -> 'event') = 'object' THEN u.payload -> 'event' ELSE NULL END, u.payload) ->> 'status'
        END AS birth_status
    FROM (
        -- Arm 1: EventRecorded by object display name (idx_journal_event_recorded_object)
        SELECT j.seq, j.event_type, j.payload
        FROM public.journal_event AS j
        WHERE pg_catalog.cardinality(v_names) > 0
          AND j.org_id = v_org_id
          AND j.graph_id = p_graph_id
          AND j.event_type = 'EventRecorded'
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'object') IS NOT NULL
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'object') = ANY(v_names)
        UNION ALL
        -- Arm 2: EventRecorded by about_entities snake_case (idx_journal_event_recorded_about_entities)
        SELECT j.seq, j.event_type, j.payload
        FROM public.journal_event AS j
        WHERE pg_catalog.cardinality(v_names) > 0
          AND j.org_id = v_org_id
          AND j.graph_id = p_graph_id
          AND j.event_type = 'EventRecorded'
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'about_entities') IS NOT NULL
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'about_entities') ?| v_names
        UNION ALL
        -- Arm 3: EventRecorded by aboutEntities camelCase (idx_journal_event_recorded_about_entities_camel)
        SELECT j.seq, j.event_type, j.payload
        FROM public.journal_event AS j
        WHERE pg_catalog.cardinality(v_names) > 0
          AND j.org_id = v_org_id
          AND j.graph_id = p_graph_id
          AND j.event_type = 'EventRecorded'
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'aboutEntities') IS NOT NULL
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) -> 'aboutEntities') ?| v_names
        UNION ALL
        -- Arm 4: EventRecorded by stable targetObjectId (#16224, idx_journal_event_recorded_target_object_id)
        SELECT j.seq, j.event_type, j.payload
        FROM public.journal_event AS j
        WHERE pg_catalog.cardinality(v_ids) > 0
          AND j.org_id = v_org_id
          AND j.graph_id = p_graph_id
          AND j.event_type = 'EventRecorded'
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'targetObjectId') IS NOT NULL
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'targetObjectId') = ANY(v_ids)
        UNION ALL
        -- Arm 5: EntityMutated(state.status string) / ObjectRegistered / SubjectAdded by stable id (idx_journal_event_lifecycle_target_id)
        SELECT j.seq, j.event_type, j.payload
        FROM public.journal_event AS j
        WHERE pg_catalog.cardinality(v_ids) > 0
          AND j.org_id = v_org_id
          AND j.graph_id = p_graph_id
          AND (
              (j.event_type = 'EntityMutated' AND jsonb_typeof(j.payload -> 'state' -> 'status') = 'string')
              OR (j.event_type IN ('ObjectRegistered', 'SubjectAdded'))
          )
          AND (COALESCE(CASE WHEN jsonb_typeof(j.payload -> 'event') = 'object' THEN j.payload -> 'event' ELSE NULL END, j.payload) ->> 'id') = ANY(v_ids)
    ) AS u
    ORDER BY u.seq ASC
    LIMIT p_limit;
END $$;

COMMENT ON FUNCTION public.record_lifecycle_events_for_batch(text, text[], text[], integer) IS
    'Hardened SECURITY DEFINER batch lifecycle event lookup over public.journal_event across all five partial-indexed arms. Tenant scope is read strictly from app.current_org_id (fail-closed 42501); no org_id parameter; tortoise_record_app EXECUTE only (#16656).';

REVOKE ALL ON FUNCTION public.record_lifecycle_events_for_batch(text, text[], text[], integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lifecycle_events_for_batch(text, text[], text[], integer)
    TO tortoise_record_app;
