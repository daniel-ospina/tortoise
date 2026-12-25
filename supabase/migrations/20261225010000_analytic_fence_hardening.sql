-- ============================================================================
-- Migration 20261225010000: Analytic fence and upgrade backfill hardening
-- ----------------------------------------------------------------------------
-- Forward-only additive hardening migration building on merged
-- 20261224020000_complete_snapshot_run_monotonic_revision.sql (#17288).
-- Safe to apply on databases upgraded from pre-20261224020000 or already on
-- 20261224020000, and idempotent on re-run without clobbering active leases.
--
-- Changes:
--   1. Snapshot `logical_source_key` on `public.connector_snapshot_runs` via
--      nullable column, generation-matched backfill, partial index, and
--      BEFORE INSERT trigger `stamp_snapshot_run_logical_source_key()`.
--   2. Idempotent upgrade-path backfill into
--      `public.connector_logical_source_state` from valid cursors and
--      generation-matched committed runs (never overwriting active leases).
--   3. Replace `public.acquire_connector_source_lease(...)` and
--      `public.complete_connector_snapshot_run(...)` (service_role only,
--      SECURITY DEFINER, search_path = public, pg_catalog) to scope committed
--      floors by `logical_source_key`, keep `max_allocated_revision >=
--      v_committed_floor`, persist `max_committed_revision` on gap-blocked
--      and revisionless paths, and only clear active leases on exact numeric
--      revision matches.
-- ============================================================================

-- Snapshot each run's logical_source_key at insert time so rotating a connector
-- to a different logical source never leaks old committed revisions onto the new key.
ALTER TABLE public.connector_snapshot_runs
    ADD COLUMN IF NOT EXISTS logical_source_key TEXT;

UPDATE public.connector_snapshot_runs r
   SET logical_source_key = COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
  FROM public.connectors c
 WHERE c.id = r.connector_id
   AND c.org_id = r.org_id
   AND r.config_generation = c.config_generation
   AND (r.logical_source_key IS NULL OR r.logical_source_key = '');

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_org_lsk
    ON public.connector_snapshot_runs(org_id, logical_source_key)
    WHERE status = 'committed';

CREATE OR REPLACE FUNCTION public.stamp_snapshot_run_logical_source_key()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
BEGIN
    IF NEW.logical_source_key IS NULL OR NEW.logical_source_key = '' THEN
        SELECT COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
          INTO NEW.logical_source_key
          FROM public.connectors c
         WHERE c.id = NEW.connector_id
           AND c.org_id = NEW.org_id
           AND c.config_generation = NEW.config_generation;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_snapshot_runs_stamp_logical_source_key ON public.connector_snapshot_runs;
CREATE TRIGGER trg_snapshot_runs_stamp_logical_source_key
    BEFORE INSERT ON public.connector_snapshot_runs
    FOR EACH ROW
    EXECUTE FUNCTION public.stamp_snapshot_run_logical_source_key();

REVOKE ALL ON FUNCTION public.stamp_snapshot_run_logical_source_key()
    FROM public, anon, authenticated;

-- Idempotent upgrade-path backfill from existing valid cursor and committed-run revisions.
-- Active lease columns are left untouched if a row already exists.
INSERT INTO public.connector_logical_source_state (
    org_id, logical_source_key, max_committed_revision, max_allocated_revision, updated_at
)
SELECT org_id, logical_source_key, MAX(rev) AS max_rev, MAX(rev) AS max_alloc, clock_timestamp()
  FROM (
      SELECT c.org_id,
             COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text) AS logical_source_key,
             (c.sync_cursor->>'source_revision')::BIGINT AS rev
        FROM public.connectors c
       WHERE c.sync_cursor IS NOT NULL
         AND jsonb_typeof(c.sync_cursor) = 'object'
         AND jsonb_typeof(c.sync_cursor->'source_revision') = 'number'
         AND (c.sync_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
      UNION ALL
      SELECT r.org_id,
             COALESCE(
                 NULLIF(r.logical_source_key, ''),
                 CASE
                     WHEN c.id IS NOT NULL AND r.config_generation = c.config_generation
                     THEN COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
                     ELSE NULL
                 END
             ) AS logical_source_key,
             (r.watermark_cursor_snapshot->>'source_revision')::BIGINT AS rev
        FROM public.connector_snapshot_runs r
        LEFT JOIN public.connectors c
          ON c.id = r.connector_id
         AND c.org_id = r.org_id
       WHERE r.status = 'committed'
         AND r.watermark_cursor_snapshot IS NOT NULL
         AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
         AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
         AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
  ) seeded
 WHERE logical_source_key IS NOT NULL AND logical_source_key <> ''
 GROUP BY org_id, logical_source_key
ON CONFLICT (org_id, logical_source_key) DO UPDATE SET
    max_committed_revision = GREATEST(public.connector_logical_source_state.max_committed_revision, EXCLUDED.max_committed_revision),
    max_allocated_revision = GREATEST(public.connector_logical_source_state.max_allocated_revision, EXCLUDED.max_allocated_revision),
    updated_at = clock_timestamp();

CREATE OR REPLACE FUNCTION public.acquire_connector_source_lease(
    p_org_id TEXT,
    p_connector_id UUID,
    p_expected_config_generation INTEGER,
    p_logical_source_key TEXT,
    p_lease_token TEXT,
    p_ttl_seconds INTEGER DEFAULT 120,
    p_min_floor BIGINT DEFAULT 0,
    p_allocate_revision BOOLEAN DEFAULT true,
    p_renew_only BOOLEAN DEFAULT false
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_actual_gen INTEGER;
    v_conn_logical_key TEXT;
    v_logical_key TEXT;
    v_current_cursor JSONB;
    v_state public.connector_logical_source_state%ROWTYPE;
    v_committed_floor BIGINT := 0;
    v_alloc_floor BIGINT := 0;
    v_lease_live BOOLEAN := false;
    v_now timestamptz;
    v_new_expires timestamptz;
    v_next_rev BIGINT;
BEGIN
    IF p_expected_config_generation IS NULL THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'missing_config_generation'
        );
    END IF;

    IF p_lease_token IS NULL OR btrim(p_lease_token) = '' THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'missing_lease_token'
        );
    END IF;

    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 900 THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'invalid_ttl_seconds'
        );
    END IF;

    IF p_min_floor IS NULL OR p_min_floor < 0 OR p_min_floor > 999999999999999998 THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'invalid_min_floor'
        );
    END IF;

    -- Lock order across all RPCs: connectors -> connector_logical_source_state.
    SELECT config_generation,
           COALESCE(NULLIF(logical_source_key, ''), source_type || ':' || id::text),
           sync_cursor
      INTO v_actual_gen, v_conn_logical_key, v_current_cursor
      FROM public.connectors
     WHERE id = p_connector_id
       AND org_id = p_org_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'connector_not_found'
        );
    END IF;

    IF v_actual_gen IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen
        );
    END IF;

    IF p_logical_source_key IS NOT NULL
       AND btrim(p_logical_source_key) <> ''
       AND btrim(p_logical_source_key) IS DISTINCT FROM v_conn_logical_key THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'logical_source_key_mismatch',
            'expected_logical_source_key', v_conn_logical_key,
            'config_generation', v_actual_gen
        );
    END IF;

    v_logical_key := v_conn_logical_key;

    PERFORM pg_advisory_xact_lock(hashtext(p_org_id), hashtext(v_logical_key));

    INSERT INTO public.connector_logical_source_state (org_id, logical_source_key)
    VALUES (p_org_id, v_logical_key)
    ON CONFLICT (org_id, logical_source_key) DO NOTHING;

    SELECT *
      INTO v_state
      FROM public.connector_logical_source_state
     WHERE org_id = p_org_id
       AND logical_source_key = v_logical_key
       FOR UPDATE;

    v_now := clock_timestamp();

    SELECT COALESCE(MAX(rev), 0)
      INTO v_committed_floor
      FROM (
          SELECT COALESCE(v_state.max_committed_revision, 0) AS rev
          UNION ALL
          SELECT (c.sync_cursor->>'source_revision')::BIGINT AS rev
            FROM public.connectors c
           WHERE c.org_id = p_org_id
             AND COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text) = v_logical_key
             AND c.sync_cursor IS NOT NULL
             AND jsonb_typeof(c.sync_cursor) = 'object'
             AND jsonb_typeof(c.sync_cursor->'source_revision') = 'number'
             AND (c.sync_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
          UNION ALL
          SELECT (r.watermark_cursor_snapshot->>'source_revision')::BIGINT AS rev
            FROM public.connector_snapshot_runs r
            LEFT JOIN public.connectors c
              ON c.id = r.connector_id
             AND c.org_id = r.org_id
           WHERE r.org_id = p_org_id
             AND COALESCE(
                 NULLIF(r.logical_source_key, ''),
                 CASE
                     WHEN c.id IS NOT NULL AND r.config_generation = c.config_generation
                     THEN COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
                     ELSE NULL
                 END
             ) = v_logical_key
             AND r.status = 'committed'
             AND r.watermark_cursor_snapshot IS NOT NULL
             AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
             AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
             AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
      ) revs;

    v_alloc_floor := GREATEST(COALESCE(v_state.max_allocated_revision, 0), v_committed_floor, p_min_floor);
    v_lease_live := (
        v_state.active_lease_token IS NOT NULL
        AND v_state.lease_expires_at IS NOT NULL
        AND v_state.lease_expires_at > v_now
        AND v_state.active_lease_connector_id IS NOT NULL
    );
    v_new_expires := v_now + make_interval(secs => p_ttl_seconds);

    IF v_lease_live AND v_state.active_lease_token <> p_lease_token THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'sync_lease_held',
            'max_committed_revision', v_committed_floor,
            'max_allocated_revision', GREATEST(COALESCE(v_state.max_allocated_revision, 0), v_committed_floor),
            'lease_expires_at', v_state.lease_expires_at,
            'config_generation', v_actual_gen
        );
    END IF;

    IF v_lease_live AND v_state.active_lease_token = p_lease_token THEN
        IF v_state.active_lease_connector_id IS DISTINCT FROM p_connector_id
           OR p_expected_config_generation < COALESCE(v_state.active_lease_generation, 1)
           OR (v_state.active_lease_rev IS NOT NULL AND v_state.active_lease_rev <= v_committed_floor) THEN
            RETURN jsonb_build_object(
                'acquired', false,
                'reason', 'stale_sync_lease',
                'max_committed_revision', v_committed_floor,
                'config_generation', v_actual_gen
            );
        END IF;

        UPDATE public.connector_logical_source_state
           SET lease_expires_at = v_new_expires,
               active_lease_generation = p_expected_config_generation,
               max_committed_revision = GREATEST(max_committed_revision, v_committed_floor),
               max_allocated_revision = GREATEST(max_allocated_revision, v_committed_floor),
               updated_at = v_now
         WHERE org_id = p_org_id
           AND logical_source_key = v_logical_key;

        RETURN jsonb_build_object(
            'acquired', true,
            'renewed', true,
            'logical_source_key', v_logical_key,
            'source_revision', v_state.active_lease_rev,
            'max_committed_revision', v_committed_floor,
            'max_allocated_revision', GREATEST(COALESCE(v_state.max_allocated_revision, 0), v_committed_floor),
            'lease_expires_at', v_new_expires,
            'config_generation', v_actual_gen
        );
    END IF;

    IF COALESCE(p_renew_only, false) THEN
        RETURN jsonb_build_object(
            'acquired', false,
            'reason', 'stale_sync_lease',
            'max_committed_revision', v_committed_floor,
            'max_allocated_revision', GREATEST(COALESCE(v_state.max_allocated_revision, 0), v_committed_floor),
            'config_generation', v_actual_gen
        );
    END IF;

    IF COALESCE(p_allocate_revision, true) THEN
        IF v_alloc_floor >= 999999999999999999 THEN
            RETURN jsonb_build_object(
                'acquired', false,
                'reason', 'source_revision_exhausted',
                'config_generation', v_actual_gen
            );
        END IF;
        v_next_rev := v_alloc_floor + 1;
        UPDATE public.connector_logical_source_state
           SET max_committed_revision = GREATEST(max_committed_revision, v_committed_floor),
               max_allocated_revision = v_next_rev,
               active_lease_token = p_lease_token,
               active_lease_rev = v_next_rev,
               active_lease_connector_id = p_connector_id,
               active_lease_generation = p_expected_config_generation,
               lease_expires_at = v_new_expires,
               updated_at = v_now
         WHERE org_id = p_org_id
           AND logical_source_key = v_logical_key;
    ELSE
        v_next_rev := NULL;
        UPDATE public.connector_logical_source_state
           SET max_committed_revision = GREATEST(max_committed_revision, v_committed_floor),
               max_allocated_revision = GREATEST(max_allocated_revision, v_committed_floor),
               active_lease_token = p_lease_token,
               active_lease_rev = NULL,
               active_lease_connector_id = p_connector_id,
               active_lease_generation = p_expected_config_generation,
               lease_expires_at = v_new_expires,
               updated_at = v_now
         WHERE org_id = p_org_id
           AND logical_source_key = v_logical_key;
    END IF;

    RETURN jsonb_build_object(
        'acquired', true,
        'renewed', false,
        'logical_source_key', v_logical_key,
        'source_revision', v_next_rev,
        'max_committed_revision', GREATEST(COALESCE(v_state.max_committed_revision, 0), v_committed_floor),
        'max_allocated_revision', GREATEST(COALESCE(v_state.max_allocated_revision, 0), v_committed_floor, COALESCE(v_next_rev, 0)),
        'lease_expires_at', v_new_expires,
        'config_generation', v_actual_gen
    );
END;
$$;

REVOKE ALL ON FUNCTION public.acquire_connector_source_lease(
    TEXT, UUID, INTEGER, TEXT, TEXT, INTEGER, BIGINT, BOOLEAN, BOOLEAN
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.acquire_connector_source_lease(
    TEXT, UUID, INTEGER, TEXT, TEXT, INTEGER, BIGINT, BOOLEAN, BOOLEAN
) TO service_role;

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
    v_current_cursor JSONB;
    v_effective_cursor JSONB;
    v_run_has_rev BOOLEAN := false;
    v_run_rev BIGINT;
    v_param_rev BIGINT;
    v_incoming_rev BIGINT;
    v_max_committed_rev BIGINT := 0;
    v_prefix_max_rev BIGINT := 0;
    v_high_rev BIGINT := 0;
    v_frontier_rev BIGINT := 0;
    v_persist_rev BIGINT := 0;
    v_run RECORD;
    v_state public.connector_logical_source_state%ROWTYPE;
    v_has_state BOOLEAN := false;
    v_now timestamptz;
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
           COALESCE(NULLIF(logical_source_key, ''), source_type || ':' || id::text),
           sync_cursor
      INTO v_actual_gen, v_logical_key, v_current_cursor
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

    PERFORM pg_advisory_xact_lock(hashtext(p_org_id), hashtext(v_logical_key));

    INSERT INTO public.connector_logical_source_state (org_id, logical_source_key)
    VALUES (p_org_id, v_logical_key)
    ON CONFLICT (org_id, logical_source_key) DO NOTHING;

    SELECT *
      INTO v_state
      FROM public.connector_logical_source_state
     WHERE org_id = p_org_id
       AND logical_source_key = v_logical_key
       FOR UPDATE;
    v_has_state := FOUND;
    v_now := clock_timestamp();

    SELECT COALESCE(MAX(rev), 0)
      INTO v_max_committed_rev
      FROM (
          SELECT CASE WHEN v_has_state THEN COALESCE(v_state.max_committed_revision, 0) ELSE 0 END AS rev
          UNION ALL
          SELECT (c.sync_cursor->>'source_revision')::BIGINT AS rev
            FROM public.connectors c
           WHERE c.org_id = p_org_id
             AND COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text) = v_logical_key
             AND c.sync_cursor IS NOT NULL
             AND jsonb_typeof(c.sync_cursor) = 'object'
             AND jsonb_typeof(c.sync_cursor->'source_revision') = 'number'
             AND (c.sync_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
          UNION ALL
          SELECT (r.watermark_cursor_snapshot->>'source_revision')::BIGINT AS rev
            FROM public.connector_snapshot_runs r
            LEFT JOIN public.connectors c
              ON c.id = r.connector_id
             AND c.org_id = r.org_id
           WHERE r.org_id = p_org_id
             AND COALESCE(
                 NULLIF(r.logical_source_key, ''),
                 CASE
                     WHEN c.id IS NOT NULL AND r.config_generation = c.config_generation
                     THEN COALESCE(NULLIF(c.logical_source_key, ''), c.source_type || ':' || c.id::text)
                     ELSE NULL
                 END
             ) = v_logical_key
             AND r.status = 'committed'
             AND r.watermark_cursor_snapshot IS NOT NULL
             AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
             AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
             AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
      ) revs;

    v_run_has_rev := (
        v_run.watermark_cursor_snapshot IS NOT NULL
        AND jsonb_typeof(v_run.watermark_cursor_snapshot) = 'object'
        AND v_run.watermark_cursor_snapshot ? 'source_revision'
    );

    IF v_run_has_rev THEN
        IF jsonb_typeof(v_run.watermark_cursor_snapshot->'source_revision') <> 'number'
           OR NOT ((v_run.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$') THEN
            RETURN jsonb_build_object(
                'committed', false,
                'cursor_advanced', false,
                'reason', 'invalid_source_revision',
                'config_generation', v_actual_gen
            );
        END IF;
        v_run_rev := (v_run.watermark_cursor_snapshot->>'source_revision')::BIGINT;
        IF p_new_cursor IS NOT NULL
           AND jsonb_typeof(p_new_cursor) = 'object'
           AND p_new_cursor ? 'source_revision' THEN
            IF jsonb_typeof(p_new_cursor->'source_revision') <> 'number'
               OR NOT ((p_new_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$') THEN
                RETURN jsonb_build_object(
                    'committed', false,
                    'cursor_advanced', false,
                    'reason', 'invalid_source_revision',
                    'config_generation', v_actual_gen
                );
            END IF;
            v_param_rev := (p_new_cursor->>'source_revision')::BIGINT;
            IF v_param_rev IS DISTINCT FROM v_run_rev THEN
                RETURN jsonb_build_object(
                    'committed', false,
                    'cursor_advanced', false,
                    'reason', 'source_revision_mismatch',
                    'expected_source_revision', v_run_rev,
                    'config_generation', v_actual_gen
                );
            END IF;
        END IF;
    END IF;

    v_effective_cursor := COALESCE(p_new_cursor, v_run.watermark_cursor_snapshot);
    IF p_new_cursor IS NOT NULL AND jsonb_typeof(p_new_cursor) <> 'object' THEN
        IF v_run_has_rev OR v_max_committed_rev > 0 THEN
            RETURN jsonb_build_object(
                'committed', false,
                'cursor_advanced', false,
                'reason', 'invalid_cursor_shape',
                'config_generation', v_actual_gen
            );
        END IF;
    ELSIF p_new_cursor IS NOT NULL
          AND jsonb_typeof(p_new_cursor) = 'object'
          AND NOT (p_new_cursor ? 'source_revision')
          AND v_run_has_rev THEN
        v_effective_cursor := p_new_cursor || jsonb_build_object(
            'source_revision',
            v_run.watermark_cursor_snapshot->'source_revision'
        );
    END IF;

    IF v_effective_cursor IS NOT NULL
       AND jsonb_typeof(v_effective_cursor) <> 'object'
       AND (v_run_has_rev OR v_max_committed_rev > 0) THEN
        RETURN jsonb_build_object(
            'committed', false,
            'cursor_advanced', false,
            'reason', 'invalid_cursor_shape',
            'config_generation', v_actual_gen
        );
    END IF;

    IF v_effective_cursor IS NOT NULL
       AND jsonb_typeof(v_effective_cursor) = 'object'
       AND v_effective_cursor ? 'source_revision' THEN
        IF jsonb_typeof(v_effective_cursor->'source_revision') <> 'number'
           OR NOT ((v_effective_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$') THEN
            RETURN jsonb_build_object(
                'committed', false,
                'cursor_advanced', false,
                'reason', 'invalid_source_revision',
                'config_generation', v_actual_gen
            );
        END IF;

        v_incoming_rev := (v_effective_cursor->>'source_revision')::BIGINT;

        IF v_incoming_rev <= v_max_committed_rev THEN
            RETURN jsonb_build_object(
                'committed', false,
                'cursor_advanced', false,
                'reason', 'stale_source_revision',
                'actual_source_revision', v_max_committed_rev,
                'config_generation', v_actual_gen
            );
        END IF;
    END IF;

    IF v_has_state
       AND v_state.active_lease_token IS NOT NULL
       AND v_state.lease_expires_at IS NOT NULL
       AND v_state.lease_expires_at > v_now
       AND v_state.active_lease_connector_id IS NOT NULL THEN
        IF v_state.active_lease_rev IS NULL
           OR v_state.active_lease_connector_id IS DISTINCT FROM p_connector_id
           OR v_state.active_lease_generation IS DISTINCT FROM p_expected_config_generation
           OR v_incoming_rev IS NULL
           OR v_incoming_rev <> v_state.active_lease_rev THEN
            RETURN jsonb_build_object(
                'committed', false,
                'cursor_advanced', false,
                'reason', 'stale_sync_lease',
                'actual_source_revision', v_state.active_lease_rev,
                'config_generation', v_actual_gen
            );
        END IF;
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

    v_cursor_text := v_effective_cursor::text;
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
           watermark_cursor_snapshot = v_effective_cursor,
           logical_source_key = COALESCE(NULLIF(logical_source_key, ''), v_logical_key)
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
        v_persist_rev := GREATEST(COALESCE(v_incoming_rev, 0), v_max_committed_rev);
        IF v_persist_rev > 0 THEN
            INSERT INTO public.connector_logical_source_state (
                org_id, logical_source_key, max_committed_revision, max_allocated_revision, updated_at
            ) VALUES (
                p_org_id, v_logical_key, v_persist_rev, v_persist_rev, v_now
            )
            ON CONFLICT (org_id, logical_source_key) DO UPDATE SET
                max_committed_revision = GREATEST(public.connector_logical_source_state.max_committed_revision, EXCLUDED.max_committed_revision),
                max_allocated_revision = GREATEST(public.connector_logical_source_state.max_allocated_revision, EXCLUDED.max_allocated_revision),
                active_lease_token = CASE
                    WHEN v_incoming_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                     AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                    THEN NULL
                    ELSE public.connector_logical_source_state.active_lease_token
                END,
                active_lease_rev = CASE
                    WHEN v_incoming_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                     AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                    THEN NULL
                    ELSE public.connector_logical_source_state.active_lease_rev
                END,
                active_lease_connector_id = CASE
                    WHEN v_incoming_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                     AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                    THEN NULL
                    ELSE public.connector_logical_source_state.active_lease_connector_id
                END,
                active_lease_generation = CASE
                    WHEN v_incoming_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                     AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                    THEN NULL
                    ELSE public.connector_logical_source_state.active_lease_generation
                END,
                lease_expires_at = CASE
                    WHEN v_incoming_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                     AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                     AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                    THEN NULL
                    ELSE public.connector_logical_source_state.lease_expires_at
                END,
                updated_at = v_now;
        END IF;
        -- An earlier window is still running/failed: commit this run's status
        -- without advancing connectors.sync_cursor or sync_status past the gap.
        RETURN jsonb_build_object(
            'committed', true,
            'cursor_advanced', false,
            'reason', 'earlier_incomplete_run',
            'blocked_by_period_start', v_earliest_incomplete
        );
    END IF;

    -- Compute the published high-water mark only from the existing cursor and
    -- the contiguous committed prefix before any unresolved gap, while keeping
    -- global v_max_committed_rev strictly for stale-revision rejection above.
    SELECT COALESCE(MAX(rev), 0)
      INTO v_prefix_max_rev
      FROM (
          SELECT CASE
                     WHEN v_current_cursor IS NOT NULL
                      AND jsonb_typeof(v_current_cursor) = 'object'
                      AND jsonb_typeof(v_current_cursor->'source_revision') = 'number'
                      AND (v_current_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
                     THEN (v_current_cursor->>'source_revision')::BIGINT
                     ELSE 0
                 END AS rev
          UNION ALL
          SELECT (r.watermark_cursor_snapshot->>'source_revision')::BIGINT AS rev
            FROM public.connector_snapshot_runs r
           WHERE r.org_id = p_org_id
             AND r.connector_id = p_connector_id
             AND r.config_generation = p_expected_config_generation
             AND r.status = 'committed'
             AND (v_earliest_incomplete IS NULL OR r.period_start < v_earliest_incomplete)
             AND r.watermark_cursor_snapshot IS NOT NULL
             AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
             AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
             AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
      ) prefix_revs;

    v_high_rev := GREATEST(COALESCE(v_incoming_rev, 0), v_prefix_max_rev);

    -- Advance through the full contiguous committed prefix before any later gap,
    -- breaking same-window ties by numeric source_revision DESC before completed_at.
    SELECT r.run_id
      INTO v_frontier_run_id
      FROM public.connector_snapshot_runs r
     WHERE r.org_id = p_org_id
       AND r.connector_id = p_connector_id
       AND r.config_generation = p_expected_config_generation
       AND r.status = 'committed'
       AND (v_earliest_incomplete IS NULL OR r.period_start < v_earliest_incomplete)
     ORDER BY r.period_end DESC,
              r.period_start DESC,
              CASE
                  WHEN r.watermark_cursor_snapshot IS NOT NULL
                   AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
                   AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
                   AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
                  THEN (r.watermark_cursor_snapshot->>'source_revision')::BIGINT
                  ELSE 0
              END DESC,
              r.completed_at DESC NULLS LAST,
              r.observed_at DESC,
              r.created_at DESC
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
     ORDER BY r.period_end DESC,
              r.period_start DESC,
              CASE
                  WHEN r.watermark_cursor_snapshot IS NOT NULL
                   AND jsonb_typeof(r.watermark_cursor_snapshot) = 'object'
                   AND jsonb_typeof(r.watermark_cursor_snapshot->'source_revision') = 'number'
                   AND (r.watermark_cursor_snapshot->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
                  THEN (r.watermark_cursor_snapshot->>'source_revision')::BIGINT
                  ELSE 0
              END DESC,
              r.completed_at DESC NULLS LAST,
              r.observed_at DESC,
              r.created_at DESC
     LIMIT 1;

    IF v_high_rev > 0 AND v_frontier_cursor IS NOT NULL THEN
        IF jsonb_typeof(v_frontier_cursor) <> 'object' THEN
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
                'reason', 'incompatible_frontier_cursor_shape',
                'config_generation', v_actual_gen
            );
        END IF;
        v_frontier_rev := CASE
            WHEN jsonb_typeof(v_frontier_cursor->'source_revision') = 'number'
             AND (v_frontier_cursor->>'source_revision') ~ '^[1-9][0-9]{0,17}$'
            THEN (v_frontier_cursor->>'source_revision')::BIGINT
            ELSE 0
        END;
        IF v_frontier_rev < v_high_rev THEN
            v_frontier_cursor := jsonb_set(
                v_frontier_cursor,
                '{source_revision}',
                to_jsonb(v_high_rev),
                true
            );
        END IF;
    END IF;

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

    v_persist_rev := GREATEST(COALESCE(v_incoming_rev, 0), v_max_committed_rev);
    IF v_persist_rev > 0 THEN
        INSERT INTO public.connector_logical_source_state (
            org_id, logical_source_key, max_committed_revision, max_allocated_revision, updated_at
        ) VALUES (
            p_org_id, v_logical_key, v_persist_rev, v_persist_rev, v_now
        )
        ON CONFLICT (org_id, logical_source_key) DO UPDATE SET
            max_committed_revision = GREATEST(public.connector_logical_source_state.max_committed_revision, EXCLUDED.max_committed_revision),
            max_allocated_revision = GREATEST(public.connector_logical_source_state.max_allocated_revision, EXCLUDED.max_allocated_revision),
            active_lease_token = CASE
                WHEN v_incoming_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                 AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                THEN NULL
                ELSE public.connector_logical_source_state.active_lease_token
            END,
            active_lease_rev = CASE
                WHEN v_incoming_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                 AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                THEN NULL
                ELSE public.connector_logical_source_state.active_lease_rev
            END,
            active_lease_connector_id = CASE
                WHEN v_incoming_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                 AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                THEN NULL
                ELSE public.connector_logical_source_state.active_lease_connector_id
            END,
            active_lease_generation = CASE
                WHEN v_incoming_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                 AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                THEN NULL
                ELSE public.connector_logical_source_state.active_lease_generation
            END,
            lease_expires_at = CASE
                WHEN v_incoming_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_connector_id = p_connector_id
                 AND public.connector_logical_source_state.active_lease_rev IS NOT NULL
                 AND public.connector_logical_source_state.active_lease_rev = v_incoming_rev
                THEN NULL
                ELSE public.connector_logical_source_state.lease_expires_at
            END,
            updated_at = v_now;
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

-- Allow a superseded-generation worker to mark its own matching running snapshot
-- failed without touching public.connectors after a config_generation bump.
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

    IF v_actual_gen IS DISTINCT FROM p_expected_config_generation THEN
        RETURN jsonb_build_object(
            'failed', true,
            'connector_marked_error', false,
            'stale_config_generation', true,
            'reason', 'stale_config_generation',
            'actual_config_generation', v_actual_gen,
            'config_generation', v_actual_gen
        );
    END IF;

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
