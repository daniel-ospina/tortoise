-- ============================================================================
-- Migration 20261217020000: Provider-neutral analytic-feed Postgres staging,
-- durable erasure tombstones, and atomic fenced snapshot commit RPC (#16575)
-- ----------------------------------------------------------------------------
-- Idempotent forward migration sorting strictly after 20261217010000.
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
    id, org_id, source_type, config, sync_status, last_sync_at,
    created_at, updated_at
) ON public.connectors TO authenticated;

GRANT ALL ON public.connectors TO service_role;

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
    error_summary             TEXT,
    completed_at              timestamptz,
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

-- ── 4b. Staging insert trigger refusing erased/tombstoned coordinates ───────

CREATE OR REPLACE FUNCTION public.trg_fn_snapshot_rows_refuse_tombstoned()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_logical_source_key TEXT;
BEGIN
    SELECT COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
      INTO v_logical_source_key
      FROM public.connectors c
     WHERE c.id = NEW.connector_id
       AND c.org_id = NEW.org_id
       FOR KEY SHARE;

    IF v_logical_source_key IS NOT NULL AND EXISTS (
        SELECT 1
          FROM public.connector_erasure_tombstones t
         WHERE t.org_id = NEW.org_id
           AND t.logical_source_key = v_logical_source_key
           AND t.external_coordinate = NEW.external_coordinate
    ) THEN
        RAISE EXCEPTION 'erased_coordinate_tombstoned: %', NEW.external_coordinate
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.trg_fn_snapshot_rows_refuse_tombstoned()
    FROM public, anon, authenticated;

DROP TRIGGER IF EXISTS trg_snapshot_rows_refuse_tombstoned ON public.connector_snapshot_rows;
CREATE TRIGGER trg_snapshot_rows_refuse_tombstoned
    BEFORE INSERT ON public.connector_snapshot_rows
    FOR EACH ROW
    EXECUTE FUNCTION public.trg_fn_snapshot_rows_refuse_tombstoned();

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
    v_logical_key TEXT;
    v_run RECORD;
    v_cursor_text TEXT;
    v_earliest_incomplete timestamptz;
    v_frontier_run_id UUID;
    v_frontier_cursor JSONB;
    v_frontier_cursor_text TEXT;
BEGIN
    IF p_expected_config_generation IS NULL THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'missing_config_generation'
        );
    END IF;

    SELECT config_generation,
           COALESCE(NULLIF(logical_source_key, ''), source_type || ':' || id::text)
      INTO v_actual_gen, v_logical_key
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

    SELECT run_id, period_start, period_end, config_generation, status, completed_at, watermark_cursor_snapshot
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

    IF v_run.status IS DISTINCT FROM 'running' THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'invalid_run_status',
            'run_status', v_run.status,
            'config_generation', v_actual_gen
        );
    END IF;

    IF EXISTS (
        SELECT 1
          FROM public.connector_snapshot_rows sr
          JOIN public.connector_erasure_tombstones t
            ON t.org_id = sr.org_id
           AND t.logical_source_key = v_logical_key
           AND t.external_coordinate = sr.external_coordinate
         WHERE sr.run_id = p_run_id
           AND sr.org_id = p_org_id
    ) THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'erased_coordinate_tombstoned',
            'config_generation', v_actual_gen
        );
    END IF;

    v_cursor_text := COALESCE(p_new_cursor, v_run.watermark_cursor_snapshot)::text;
    IF v_cursor_text IS NOT NULL AND v_cursor_text <> '' AND EXISTS (
        SELECT 1
          FROM public.connector_erasure_tombstones t
         WHERE t.org_id = p_org_id
           AND t.logical_source_key = v_logical_key
           AND t.external_coordinate <> ''
           AND (
               v_cursor_text ~ (
                   '(^|[^A-Za-z0-9_-])'
                   || regexp_replace(t.external_coordinate, '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g')
                   || '($|[^A-Za-z0-9_-])'
               )
               OR (
                   position(':' in t.external_coordinate) > 0
                   AND length(reverse(split_part(reverse(t.external_coordinate), ':', 1))) >= 4
                   AND v_cursor_text ~ (
                       '(^|[^A-Za-z0-9_-])'
                       || regexp_replace(
                           reverse(split_part(reverse(t.external_coordinate), ':', 1)),
                           '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g'
                       )
                       || '($|[^A-Za-z0-9_-])'
                   )
               )
           )
    ) THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'erased_cursor_tombstoned',
            'config_generation', v_actual_gen
        );
    END IF;

    UPDATE public.connector_snapshot_runs
       SET status = 'committed',
           completed_at = now(),
           watermark_cursor_snapshot = COALESCE(p_new_cursor, watermark_cursor_snapshot)
     WHERE run_id = p_run_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id;

    -- Find the earliest incomplete window under this config_generation.
    -- Both 'running' and 'failed' runs block unless a 'committed' replacement
    -- for that exact (period_start, period_end) already exists under this gen.
    SELECT MIN(r.period_start)
      INTO v_earliest_incomplete
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND r.status IN ('running', 'failed')
       AND NOT EXISTS (
           SELECT 1
             FROM public.connector_snapshot_runs c
            WHERE c.org_id = r.org_id
              AND c.connector_id = r.connector_id
              AND c.config_generation = r.config_generation
              AND c.status = 'committed'
              AND c.period_start = r.period_start
              AND c.period_end = r.period_end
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

    -- Advance through the full contiguous committed prefix before any later gap,
    -- preserving the latest non-null cursor snapshot across the prefix.
    SELECT r.run_id
      INTO v_frontier_run_id
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND r.status = 'committed'
       AND (v_earliest_incomplete IS NULL OR r.period_start < v_earliest_incomplete)
     ORDER BY r.period_end DESC, r.period_start DESC, r.completed_at DESC NULLS LAST,
              r.observed_at DESC, r.created_at DESC
     LIMIT 1;

    SELECT r.watermark_cursor_snapshot
      INTO v_frontier_cursor
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND r.status = 'committed'
       AND (v_earliest_incomplete IS NULL OR r.period_start < v_earliest_incomplete)
       AND r.watermark_cursor_snapshot IS NOT NULL
     ORDER BY r.period_end DESC, r.period_start DESC, r.completed_at DESC NULLS LAST,
              r.observed_at DESC, r.created_at DESC
     LIMIT 1;

    v_frontier_cursor_text := v_frontier_cursor::text;
    IF v_frontier_cursor_text IS NOT NULL AND v_frontier_cursor_text <> '' AND EXISTS (
        SELECT 1
          FROM public.connector_erasure_tombstones t
         WHERE t.org_id = p_org_id
           AND t.logical_source_key = v_logical_key
           AND t.external_coordinate <> ''
           AND (
               v_frontier_cursor_text ~ (
                   '(^|[^A-Za-z0-9_-])'
                   || regexp_replace(t.external_coordinate, '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g')
                   || '($|[^A-Za-z0-9_-])'
               )
               OR (
                   position(':' in t.external_coordinate) > 0
                   AND length(reverse(split_part(reverse(t.external_coordinate), ':', 1))) >= 4
                   AND v_frontier_cursor_text ~ (
                       '(^|[^A-Za-z0-9_-])'
                       || regexp_replace(
                           reverse(split_part(reverse(t.external_coordinate), ':', 1)),
                           '([.^$*+?(){}|\\[-]|\\])', '\\\1', 'g'
                       )
                       || '($|[^A-Za-z0-9_-])'
                   )
               )
           )
    ) THEN
        UPDATE public.connector_snapshot_runs
           SET status = v_run.status,
               completed_at = v_run.completed_at,
               watermark_cursor_snapshot = v_run.watermark_cursor_snapshot
         WHERE run_id = p_run_id
           AND org_id = p_org_id
           AND connector_id = p_connector_id;
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'erased_cursor_tombstoned',
            'config_generation', v_actual_gen
        );
    END IF;

    UPDATE public.connectors
       SET sync_status = CASE
               WHEN v_earliest_incomplete IS NULL THEN 'completed'
               ELSE sync_status
           END,
           sync_cursor = COALESCE(v_frontier_cursor, sync_cursor),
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
        'frontier_run_id', v_frontier_run_id,
        'sync_cursor', v_frontier_cursor
    );
END;
$$;

REVOKE ALL ON FUNCTION public.complete_connector_snapshot_run(UUID, TEXT, UUID, INTEGER, JSONB)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_connector_snapshot_run(UUID, TEXT, UUID, INTEGER, JSONB)
    TO service_role;

-- ── 6. Atomic fenced snapshot failure RPC ───────────────────────────────────

CREATE OR REPLACE FUNCTION public.fail_connector_snapshot_run(
    p_org_id TEXT,
    p_connector_id UUID,
    p_run_id UUID,
    p_expected_config_generation INTEGER,
    p_error TEXT DEFAULT ''
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_actual_gen INTEGER;
    v_run RECORD;
    v_newer_committed BOOLEAN := false;
BEGIN
    IF p_expected_config_generation IS NULL THEN
        RETURN jsonb_build_object(
            'failed', false,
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
            'failed', false,
            'reason', 'connector_not_found'
        );
    END IF;

    IF v_actual_gen IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'failed', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen
        );
    END IF;

    SELECT run_id, period_start, period_end, config_generation, status
      INTO v_run
      FROM public.connector_snapshot_runs
     WHERE run_id = p_run_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object(
            'failed', false,
            'reason', 'run_not_found'
        );
    END IF;

    IF v_run.config_generation IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'failed', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen
        );
    END IF;

    IF v_run.status IS DISTINCT FROM 'running' THEN
        RETURN jsonb_build_object(
            'failed', false,
            'reason', 'invalid_run_status',
            'run_status', v_run.status,
            'config_generation', v_actual_gen
        );
    END IF;

    UPDATE public.connector_snapshot_runs
       SET status = 'failed',
           error_summary = COALESCE(p_error, ''),
           completed_at = now()
     WHERE run_id = p_run_id
       AND org_id = p_org_id
       AND connector_id = p_connector_id;

    SELECT EXISTS (
        SELECT 1
          FROM public.connector_snapshot_runs r
         WHERE r.org_id = p_org_id
           AND r.connector_id = p_connector_id
           AND r.config_generation = p_expected_config_generation
           AND r.status = 'committed'
           AND r.run_id <> p_run_id
           AND r.period_start >= v_run.period_start
    ) INTO v_newer_committed;

    IF NOT v_newer_committed THEN
        UPDATE public.connectors
           SET sync_status = 'error',
               last_error = COALESCE(p_error, ''),
               updated_at = now()
         WHERE id = p_connector_id
           AND org_id = p_org_id
           AND config_generation = p_expected_config_generation;
    END IF;

    RETURN jsonb_build_object(
        'failed', true,
        'connector_marked_error', NOT v_newer_committed
    );
END;
$$;

REVOKE ALL ON FUNCTION public.fail_connector_snapshot_run(TEXT, UUID, UUID, INTEGER, TEXT)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.fail_connector_snapshot_run(TEXT, UUID, UUID, INTEGER, TEXT)
    TO service_role;

-- ── 7. Atomic OAuth org + connector renewal RPC ─────────────────────────────

CREATE OR REPLACE FUNCTION public.renew_oauth_org_and_connector(
    p_org_id TEXT,
    p_token_enc TEXT,
    p_github_org TEXT,
    p_source_type TEXT,
    p_credential_enc TEXT,
    p_config JSONB DEFAULT NULL,
    p_graph_id TEXT DEFAULT NULL,
    p_admission_scope TEXT DEFAULT NULL,
    p_logical_source_key TEXT DEFAULT NULL,
    p_expected_config_generation INTEGER DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_conn public.connectors%ROWTYPE;
    v_inserted public.connectors%ROWTYPE;
    v_updated public.connectors%ROWTYPE;
    v_new_gen INTEGER;
    v_rotating BOOLEAN;
    v_eff_config JSONB;
    v_eff_graph TEXT;
    v_eff_scope TEXT;
    v_eff_key TEXT;
BEGIN
    PERFORM 1
      FROM public.organizations o
     WHERE o.id = p_org_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'organization_not_found: %', p_org_id
            USING ERRCODE = 'P0002';
    END IF;

    SELECT *
      INTO v_conn
      FROM public.connectors
     WHERE org_id = p_org_id
       AND source_type = p_source_type
       FOR UPDATE;

    IF FOUND THEN
        IF p_expected_config_generation IS NULL THEN
            RETURN jsonb_build_object(
                'ok', false,
                'reason', 'connector_exists_conflict',
                'connector_id', v_conn.id,
                'config_generation', v_conn.config_generation
            );
        END IF;

        IF v_conn.config_generation IS DISTINCT FROM p_expected_config_generation THEN
            RETURN jsonb_build_object(
                'ok', false,
                'reason', 'stale_config_generation',
                'connector_id', v_conn.id,
                'config_generation', v_conn.config_generation
            );
        END IF;

        v_eff_config := COALESCE(p_config, v_conn.config);
        v_eff_graph := COALESCE(p_graph_id, v_conn.graph_id);
        v_eff_scope := COALESCE(p_admission_scope, v_conn.admission_scope);
        v_eff_key := COALESCE(p_logical_source_key, v_conn.logical_source_key);
        v_rotating := (
            (p_config IS NOT NULL AND p_config IS DISTINCT FROM v_conn.config)
            OR (p_graph_id IS NOT NULL AND p_graph_id IS DISTINCT FROM v_conn.graph_id)
            OR (p_admission_scope IS NOT NULL AND p_admission_scope IS DISTINCT FROM v_conn.admission_scope)
            OR (p_logical_source_key IS NOT NULL AND p_logical_source_key IS DISTINCT FROM v_conn.logical_source_key)
        );
        v_new_gen := COALESCE(v_conn.config_generation, 1) + 1;

        UPDATE public.organizations
           SET github_token_enc = p_token_enc,
               github_org = p_github_org
         WHERE id = p_org_id;

        UPDATE public.connectors
           SET credential_enc = p_credential_enc,
               config = v_eff_config,
               graph_id = v_eff_graph,
               admission_scope = v_eff_scope,
               logical_source_key = v_eff_key,
               config_generation = v_new_gen,
               sync_cursor = CASE WHEN v_rotating THEN NULL ELSE sync_cursor END,
               last_error = CASE WHEN v_rotating THEN NULL ELSE last_error END,
               sync_status = CASE WHEN v_rotating THEN 'idle' ELSE sync_status END,
               updated_at = now()
         WHERE id = v_conn.id
           AND org_id = p_org_id
         RETURNING * INTO v_updated;

        RETURN jsonb_build_object(
            'ok', true,
            'action', 'rotated',
            'connector', to_jsonb(v_updated) - 'credential_enc'
        );
    END IF;

    IF p_expected_config_generation IS NOT NULL THEN
        RETURN jsonb_build_object(
            'ok', false,
            'reason', 'connector_not_found'
        );
    END IF;

    UPDATE public.organizations
       SET github_token_enc = p_token_enc,
           github_org = p_github_org
     WHERE id = p_org_id;

    INSERT INTO public.connectors (
        org_id,
        source_type,
        credential_enc,
        config,
        graph_id,
        admission_scope,
        logical_source_key,
        config_generation
    ) VALUES (
        p_org_id,
        p_source_type,
        p_credential_enc,
        COALESCE(p_config, '{}'::jsonb),
        p_graph_id,
        COALESCE(p_admission_scope, 'org:default'),
        COALESCE(p_logical_source_key, ''),
        1
    )
    RETURNING * INTO v_inserted;

    RETURN jsonb_build_object(
        'ok', true,
        'action', 'created',
        'connector', to_jsonb(v_inserted) - 'credential_enc'
    );
END;
$$;

REVOKE ALL ON FUNCTION public.renew_oauth_org_and_connector(
    TEXT, TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT, TEXT, INTEGER
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.renew_oauth_org_and_connector(
    TEXT, TEXT, TEXT, TEXT, TEXT, JSONB, TEXT, TEXT, TEXT, INTEGER
) TO service_role;
