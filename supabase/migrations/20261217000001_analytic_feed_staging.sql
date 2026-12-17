-- ============================================================================
-- Migration 20261217000001: Provider-neutral analytic-feed Postgres staging,
-- durable erasure tombstones, and atomic fenced snapshot commit RPC (#16575)
-- ----------------------------------------------------------------------------
-- Idempotent forward migration sorting strictly after 20261216235959.
--
-- 1. Widens public.connectors:
--    - replaces the static source_type CHECK with a provider-neutral slug
--      CHECK (`^[a-z][a-z0-9_]{1,63}$`) so runtime-registered analytic feeds
--      need no per-provider schema edits;
--    - adds `graph_id TEXT`, `admission_scope TEXT NOT NULL DEFAULT 'org:default'`,
--      `config_generation INTEGER NOT NULL DEFAULT 1`, and
--      `logical_source_key TEXT NOT NULL DEFAULT ''`;
--    - re-applies REVOKE ALL + column-level GRANT SELECT excluding
--      `credential_enc`.
-- 2. Adds shared PII-minimized staging tables (strictly upstream of live_write;
--    NEVER a rebuild authority — service_role ONLY, ZERO anon/authenticated
--    access):
--    - public.connector_snapshot_runs
--    - public.connector_snapshot_rows
--    - public.connector_erasure_tombstones (connector_id ON DELETE SET NULL,
--      uniquely keyed on (org_id, logical_source_key, external_coordinate) so
--      tombstones survive connector disconnect and reconnect)
-- 3. Defines atomic `public.complete_connector_snapshot_run(...)` RPC enforcing
--    `config_generation` fencing AND contiguous complete-prefix cursor advance.
-- ============================================================================

-- ── 1. public.connectors widening ───────────────────────────────────────────

ALTER TABLE public.connectors
    ADD COLUMN IF NOT EXISTS graph_id TEXT,
    ADD COLUMN IF NOT EXISTS admission_scope TEXT NOT NULL DEFAULT 'org:default',
    ADD COLUMN IF NOT EXISTS config_generation INTEGER NOT NULL DEFAULT 1
        CHECK (config_generation >= 1),
    ADD COLUMN IF NOT EXISTS logical_source_key TEXT NOT NULL DEFAULT '';

-- Drop any prior source_type CHECK constraint (named or auto-named) safely.
DO $$
DECLARE
    con_name TEXT;
BEGIN
    FOR con_name IN
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'connectors'
          AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) ILIKE '%source_type%'
    LOOP
        EXECUTE format('ALTER TABLE public.connectors DROP CONSTRAINT IF EXISTS %I', con_name);
    END LOOP;
END $$;

ALTER TABLE public.connectors
    ADD CONSTRAINT connectors_source_type_slug_check
    CHECK (source_type ~ '^[a-z][a-z0-9_]{1,63}$');

-- Re-assert column-level protection: credential_enc stays service_role-only.
REVOKE ALL ON public.connectors FROM anon, authenticated, public;

GRANT SELECT (
    id, org_id, source_type, config, sync_status, sync_cursor,
    last_sync_at, last_error, graph_id, admission_scope, config_generation,
    logical_source_key, created_at, updated_at
) ON public.connectors TO authenticated;

-- ── 2. public.connector_snapshot_runs ───────────────────────────────────────
-- Strictly upstream of live_write; service_role-only (no authenticated SELECT).

CREATE TABLE IF NOT EXISTS public.connector_snapshot_runs (
    run_id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                    TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_id                  TEXT NOT NULL,
    connector_id              UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    config_generation         INTEGER NOT NULL CHECK (config_generation >= 1),
    provider                  TEXT NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_]{1,63}$'),
    period_start              timestamptz NOT NULL,
    period_end                timestamptz NOT NULL,
    observed_at               timestamptz NOT NULL DEFAULT now(),
    definition_version        TEXT NOT NULL DEFAULT 'v1',
    status                    TEXT NOT NULL DEFAULT 'running' CHECK (status IN (
                                  'running', 'committed', 'failed', 'erased'
                              )),
    watermark_cursor_snapshot JSONB,
    payload_hash              TEXT NOT NULL,
    created_at                timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_org_connector_observed
    ON public.connector_snapshot_runs(org_id, connector_id, observed_at DESC);

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_provider_period
    ON public.connector_snapshot_runs(org_id, provider, period_start, period_end);

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_conn_gen_period
    ON public.connector_snapshot_runs(org_id, connector_id, config_generation, period_start);

ALTER TABLE public.connector_snapshot_runs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_snapshot_runs_read_org ON public.connector_snapshot_runs;
DROP POLICY IF EXISTS connector_snapshot_runs_service_role_all ON public.connector_snapshot_runs;
CREATE POLICY connector_snapshot_runs_service_role_all ON public.connector_snapshot_runs
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON public.connector_snapshot_runs FROM anon, authenticated, public;
GRANT ALL ON public.connector_snapshot_runs TO service_role;

-- ── 3. public.connector_snapshot_rows ───────────────────────────────────────
-- PII-minimized tabular staging rows; service_role-only.

CREATE TABLE IF NOT EXISTS public.connector_snapshot_rows (
    row_id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id                   UUID NOT NULL REFERENCES public.connector_snapshot_runs(run_id) ON DELETE CASCADE,
    org_id                   TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id             UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    provider                 TEXT NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_]{1,63}$'),
    entity_kind              TEXT NOT NULL,
    external_coordinate      TEXT NOT NULL,
    effective_at             timestamptz NOT NULL,
    normalized_payload_jsonb JSONB NOT NULL DEFAULT '{}',
    expires_at               timestamptz,
    created_at               timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshot_rows_run_coord
    ON public.connector_snapshot_rows(run_id, entity_kind, external_coordinate);

CREATE INDEX IF NOT EXISTS idx_snapshot_rows_org_coord
    ON public.connector_snapshot_rows(org_id, connector_id, external_coordinate);

CREATE INDEX IF NOT EXISTS idx_snapshot_rows_expires
    ON public.connector_snapshot_rows(expires_at)
    WHERE expires_at IS NOT NULL;

ALTER TABLE public.connector_snapshot_rows ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_snapshot_rows_read_org ON public.connector_snapshot_rows;
DROP POLICY IF EXISTS connector_snapshot_rows_service_role_all ON public.connector_snapshot_rows;
CREATE POLICY connector_snapshot_rows_service_role_all ON public.connector_snapshot_rows
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON public.connector_snapshot_rows FROM anon, authenticated, public;
GRANT ALL ON public.connector_snapshot_rows TO service_role;

-- ── 4. public.connector_erasure_tombstones ──────────────────────────────────
-- Durable non-resurrecting erasure markers. `connector_id` uses ON DELETE SET
-- NULL and the uniqueness identity is `(org_id, logical_source_key,
-- external_coordinate)` so disconnecting and reconnecting a connector under a
-- new connector_id preserves every tombstone. Service-role only.

CREATE TABLE IF NOT EXISTS public.connector_erasure_tombstones (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id              TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id        UUID REFERENCES public.connectors(id) ON DELETE SET NULL,
    logical_source_key  TEXT NOT NULL CHECK (logical_source_key <> ''),
    external_coordinate TEXT NOT NULL,
    reason              TEXT NOT NULL DEFAULT 'gdpr_erasure',
    erased_at           timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_erasure_tombstones_org_source_coord
    ON public.connector_erasure_tombstones(org_id, logical_source_key, external_coordinate);

CREATE INDEX IF NOT EXISTS idx_erasure_tombstones_org_connector
    ON public.connector_erasure_tombstones(org_id, connector_id)
    WHERE connector_id IS NOT NULL;

ALTER TABLE public.connector_erasure_tombstones ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_erasure_tombstones_read_org ON public.connector_erasure_tombstones;
DROP POLICY IF EXISTS connector_erasure_tombstones_service_role_all ON public.connector_erasure_tombstones;
CREATE POLICY connector_erasure_tombstones_service_role_all ON public.connector_erasure_tombstones
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON public.connector_erasure_tombstones FROM anon, authenticated, public;
GRANT ALL ON public.connector_erasure_tombstones TO service_role;

-- ── 5. Atomic fenced snapshot commit RPC ────────────────────────────────────
-- Enforces BOTH:
--   1. `connectors.config_generation = p_expected_config_generation` under a
--      row-level FOR UPDATE lock so stale workers can never advance cursors or
--      mark runs committed under a superseded configuration;
--   2. Contiguous complete-prefix cursor advancement: if any earlier window
--      (`period_start < current.period_start`) under the same
--      `config_generation` is still incomplete (`running`, or `failed` without
--      a committed replacement for that `(period_start, period_end)`), this run
--      is marked `committed` (storing its cursor snapshot) WITHOUT advancing
--      `connectors.sync_cursor` or `connectors.sync_status` past the gap. Once
--      the gap closes, the cursor advances through the full contiguous
--      committed prefix.

CREATE OR REPLACE FUNCTION public.complete_connector_snapshot_run(
    p_run_id UUID,
    p_org_id TEXT,
    p_connector_id UUID,
    p_expected_config_generation INTEGER,
    p_new_cursor JSONB DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_actual_gen INTEGER;
    v_run RECORD;
    v_earliest_incomplete timestamptz;
    v_frontier RECORD;
BEGIN
    IF p_expected_config_generation IS NULL THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'missing_config_generation'
        );
    END IF;

    SELECT config_generation
      INTO v_actual_gen
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'connector_not_found'
        );
    END IF;

    IF v_actual_gen IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen
        );
    END IF;

    SELECT run_id, period_start, period_end, config_generation, status, watermark_cursor_snapshot
      INTO v_run
      FROM public.connector_snapshot_runs
     WHERE run_id = p_run_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'run_not_found'
        );
    END IF;

    IF v_run.config_generation IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen
        );
    END IF;

    UPDATE public.connector_snapshot_runs
       SET status = 'committed',
           watermark_cursor_snapshot = COALESCE(p_new_cursor, watermark_cursor_snapshot)
     WHERE run_id = p_run_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id;

    -- Find the earliest incomplete window under this config_generation.
    -- Any 'running' run blocks advancing past its period_start; a 'failed' run
    -- blocks unless a 'committed' run for the same (period_start, period_end)
    -- already replaced it under this config_generation.
    SELECT MIN(r.period_start)
      INTO v_earliest_incomplete
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND (
           r.status = 'running'
           OR (
               r.status = 'failed'
               AND NOT EXISTS (
                   SELECT 1
                     FROM public.connector_snapshot_runs c
                    WHERE c.org_id = r.org_id
                      AND c.connector_id = r.connector_id
                      AND c.config_generation = r.config_generation
                      AND c.status = 'committed'
                      AND c.period_start = r.period_start
                      AND c.period_end = r.period_end
               )
           )
       );

    IF v_earliest_incomplete IS NOT NULL AND v_run.period_start >= v_earliest_incomplete THEN
        -- An earlier window is still running/failed: commit this run's status
        -- without advancing connectors.sync_cursor or sync_status past the gap.
        RETURN jsonb_build_object(
            'committed', true,
            'cursor_advanced', false,
            'reason', 'earlier_incomplete_run',
            'blocked_by_period_start', v_earliest_incomplete
        );
    END IF;

    -- Advance through the full contiguous committed prefix before any later gap.
    SELECT r.run_id, r.watermark_cursor_snapshot
      INTO v_frontier
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND r.status = 'committed'
       AND (v_earliest_incomplete IS NULL OR r.period_start < v_earliest_incomplete)
     ORDER BY r.period_end DESC, r.period_start DESC, r.observed_at DESC, r.created_at DESC
     LIMIT 1;

    UPDATE public.connectors
       SET sync_status = CASE
               WHEN v_earliest_incomplete IS NULL THEN 'completed'
               ELSE sync_status
           END,
           sync_cursor = COALESCE(v_frontier.watermark_cursor_snapshot, sync_cursor),
           last_error = CASE
               WHEN v_earliest_incomplete IS NULL THEN NULL
               ELSE last_error
           END,
           last_sync_at = now(),
           updated_at = now()
     WHERE id = p_connector_id
       AND org_id = p_org_id
       AND config_generation = p_expected_config_generation;

    RETURN jsonb_build_object(
        'committed', true,
        'cursor_advanced', true,
        'frontier_run_id', v_frontier.run_id,
        'sync_cursor', v_frontier.watermark_cursor_snapshot
    );
END;
$$;

REVOKE ALL ON FUNCTION public.complete_connector_snapshot_run(UUID, TEXT, UUID, INTEGER, JSONB)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_connector_snapshot_run(UUID, TEXT, UUID, INTEGER, JSONB)
    TO service_role;
