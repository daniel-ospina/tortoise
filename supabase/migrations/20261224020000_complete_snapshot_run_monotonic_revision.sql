-- ============================================================================
-- Migration 20261224020000: Enforce monotonic source_revision inside
-- public.complete_connector_snapshot_run under the connector FOR UPDATE lock
-- ----------------------------------------------------------------------------
-- Forward-only additive migration refining the function installed by
-- 20261217020000_analytic_feed_staging.sql. Preserves every existing guard
-- (config_generation fencing, erasure tombstones, contiguous complete-prefix
-- cursor advancement, and service_role-only grants).
--
-- Provider-neutral additions:
--   1. When the effective cursor JSON object carries `source_revision`,
--      require it to be a positive integer (1..999999999999999999) and strictly
--      greater than the maximum committed `source_revision` across
--      `connectors.sync_cursor` and committed `connector_snapshot_runs` in the
--      same `config_generation` (checked under FOR UPDATE before mutating the
--      run row). Rejects malformed values with `invalid_source_revision` and
--      stale/duplicate values with `stale_source_revision`.
--   2. Break same-window frontier ties by numeric `source_revision DESC`
--      ahead of `completed_at DESC NULLS LAST`.
--   3. Preserve the monotonic `source_revision` high-water mark on
--      `connectors.sync_cursor` when an earlier-window backfill closes a gap.
-- ============================================================================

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
    v_incoming_rev BIGINT;
    v_max_committed_rev BIGINT := 0;
    v_high_rev BIGINT := 0;
    v_frontier_rev BIGINT := 0;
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

    SELECT COALESCE(MAX(rev), 0)
      INTO v_max_committed_rev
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

    v_high_rev := GREATEST(COALESCE(v_incoming_rev, 0), v_max_committed_rev);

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
           watermark_cursor_snapshot = v_effective_cursor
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
