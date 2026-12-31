-- ============================================================================
-- Migration 20261231235900: capacity_census() material-active org calibration
-- (#17956, follows #17427)
-- ----------------------------------------------------------------------------
-- WHY THIS EXISTS. `public.capacity_census()` (20261226000000) counted EVERY
-- org touched in `record_cursor` or `metering_records` within 7 days as
-- `active_orgs_7d`. That counted provisioning/smoke/zero-event touches as real
-- tenants: the hosted tripwire fired RED four consecutive days (#17527) with
-- `active_orgs_7d = 54-56 >= 8` while one org held 99.86% of rows (339,439
-- points) and the other 53 orgs combined held 463 points (0.14%).
--
-- WHAT THIS ADDS.
--
--   * `active_orgs_7d` and `touched_orgs_7d` remain the RAW count of orgs with
--     a control-table touch in the last 7 days (backward compatible with the
--     #17427 payload and useful visibility into onboarding/smoke traffic).
--   * `material_active_orgs_7d` is the calibrated count of materially active
--     orgs: orgs with `journal_events_7d >= 100`. The activity floor excludes
--     zero-event/trivial/synthetic orgs while keeping any real light tenant
--     that is actually writing. Lifetime `stored_bytes` is deliberately NOT
--     part of the activity test (`sum(metering_records.postgres_bytes_written)`
--     is cumulative across all periods and never decays); storage load is
--     already represented in `deu_total`.
--   * Each per-org row carries a `material` boolean so the payload decomposes
--     the raw-vs-material gap without a second query.
--   * Totals (`journal_events_7d_total`, `stored_bytes_total`, `deu_total`)
--     still sum over EVERY touched org, so the load arithmetic is unchanged.
--   * `calibration.material_min_events_7d = 100` rides in the payload so the
--     tripwire and a reader share the same constant.
--
-- THRESHOLDS ARE NOT CHANGED HERE. The calibrated Yellow/Red numbers (>=7 /
-- >=8 active orgs, >=6.0 / >=8.0 DEU, >60% / >70% resource, >750 MB RSS) stay
-- owned by the tripwire; this migration only calibrates what qualifies as an
-- active org, and the Python tripwire recomputes `material` from raw
-- per-org fields so it is correct even before this owner-gated migration is
-- applied.
--
-- SAFETY. No new journal access: the function body is the #17427 PK-probe /
-- bounded-seq-range implementation with only the material classification added.
-- SECURITY DEFINER, empty search_path, 2s statement_timeout, service_role-only
-- EXECUTE grants. Idempotent: `CREATE OR REPLACE FUNCTION`.
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE OR REPLACE FUNCTION public.capacity_census()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = ''
SET statement_timeout = '2s'
AS $$
DECLARE
    v_cutoff        timestamptz := pg_catalog.now() - interval '7 days';
    v_db_bytes      bigint := 0;
    v_journal_bytes bigint := 0;
    v_journal_rows  bigint := 0;
    v_seq_scans     bigint := 0;
    v_idx_scans     bigint := 0;
    v_blks_hit      bigint;
    v_blks_read     bigint;
    v_stats_reset   timestamptz;
    v_cache_ratio   numeric;
    v_active_orgs   integer := 0;
    v_touched_orgs  integer := 0;
    v_material_active_orgs integer := 0;
    v_events_total  bigint := 0;
    v_stored_total  bigint := 0;
    v_deu_total     numeric := 0;
    v_org_rows      jsonb := '[]'::jsonb;
    v_org           record;
    v_graph         record;
    v_max_seq       bigint;
    v_base_seq      bigint;
    v_lo            bigint;
    v_hi            bigint;
    v_mid           bigint;
    v_mid_ts        timestamptz;
    v_events_7d     bigint;
    v_org_events    bigint;
    v_stored_bytes  bigint;
    v_events_deu    numeric;
    v_storage_deu   numeric;
    v_deu           numeric;
    v_org_basis     text;
    v_material      boolean := false;
    v_material_min_events bigint := 100;
    v_any_probe     boolean := false;
BEGIN
    -- ── 1. Footprint: catalog + cumulative-stat views only ─────────────────
    v_db_bytes := pg_catalog.pg_database_size(pg_catalog.current_database());
    v_journal_bytes := pg_catalog.pg_total_relation_size(
        'public.journal_event'::regclass);

    SELECT coalesce(s.n_live_tup, 0),
           coalesce(s.seq_scan, 0),
           coalesce(s.idx_scan, 0)
      INTO v_journal_rows, v_seq_scans, v_idx_scans
      FROM pg_catalog.pg_stat_user_tables AS s
     WHERE s.relid = 'public.journal_event'::regclass;
    v_journal_rows := coalesce(v_journal_rows, 0);
    v_seq_scans := coalesce(v_seq_scans, 0);
    v_idx_scans := coalesce(v_idx_scans, 0);

    -- ── 2. Live Postgres cache hit ratio ────────────────────────────────────
    SELECT d.blks_hit, d.blks_read, d.stats_reset
      INTO v_blks_hit, v_blks_read, v_stats_reset
      FROM pg_catalog.pg_stat_database AS d
     WHERE d.datname = pg_catalog.current_database();
    IF coalesce(v_blks_hit, 0) + coalesce(v_blks_read, 0) > 0 THEN
        v_cache_ratio := round(
            v_blks_hit::numeric
            / (v_blks_hit + v_blks_read)::numeric, 6);
    END IF;

    -- ── 3. Touched orgs (7d): small control tables, never the journal ──────
    FOR v_org IN
        SELECT a.org_id
          FROM (
                SELECT rc.org_id
                  FROM public.record_cursor AS rc
                 WHERE rc.updated_at >= v_cutoff
                UNION
                SELECT mr.org_id
                  FROM public.metering_records AS mr
                 WHERE mr.updated_at >= v_cutoff
               ) AS a
         ORDER BY a.org_id
    LOOP
        v_org_events := 0;
        v_org_basis := 'seq_delta';

        FOR v_graph IN
            SELECT g.id AS graph_id,
                   (SELECT rc.seq
                      FROM public.record_cursor AS rc
                     WHERE rc.org_id = g.org_id
                       AND rc.graph_id = g.id
                       AND rc.mode = 'active') AS cursor_seq,
                   (SELECT rc.updated_at
                      FROM public.record_cursor AS rc
                     WHERE rc.org_id = g.org_id
                       AND rc.graph_id = g.id) AS cursor_updated_at
              FROM public.graphs AS g
             WHERE g.org_id = v_org.org_id
             ORDER BY g.id
        LOOP
            -- Current max seq: active cursor row when present, else one PK
            -- rightmost leaf probe (never a sequential scan).
            v_max_seq := v_graph.cursor_seq;
            IF v_max_seq IS NULL THEN
                SELECT j.seq
                  INTO v_max_seq
                  FROM public.journal_event AS j
                 WHERE j.org_id = v_org.org_id
                   AND j.graph_id = v_graph.graph_id
                 ORDER BY j.seq DESC
                 LIMIT 1;
            END IF;
            IF v_max_seq IS NULL THEN
                CONTINUE;
            END IF;

            -- Preferred basis: exact seq delta against a >=7d-old snapshot.
            SELECT s.seq
              INTO v_base_seq
              FROM public.capacity_census_snapshot AS s
             WHERE s.org_id = v_org.org_id
               AND s.graph_id = v_graph.graph_id
               AND s.captured_at <= v_cutoff
             ORDER BY s.captured_at DESC
             LIMIT 1;

            IF v_base_seq IS NOT NULL THEN
                v_events_7d := greatest(0, v_max_seq - v_base_seq);
            ELSE
                -- Fallback: PK binary search on recorded_at over [1, max_seq].
                -- NO newest-row shortcut: a backdated newest row must not zero
                -- the graph (recorded_at is the event ts, not write time).
                v_any_probe := true;
                v_lo := 1;
                v_hi := v_max_seq + 1;
                WHILE v_lo < v_hi LOOP
                    v_mid := (v_lo + v_hi) / 2;
                    SELECT j.recorded_at
                      INTO v_mid_ts
                      FROM public.journal_event AS j
                     WHERE j.org_id = v_org.org_id
                       AND j.graph_id = v_graph.graph_id
                       AND j.seq = v_mid;
                    IF v_mid_ts IS NOT NULL AND v_mid_ts >= v_cutoff THEN
                        v_hi := v_mid;
                    ELSE
                        v_lo := v_mid + 1;
                    END IF;
                END LOOP;
                IF v_graph.cursor_seq IS NOT NULL THEN
                    -- Active cursor positions are allocated contiguously.
                    v_events_7d := greatest(0, v_max_seq - v_lo + 1);
                ELSE
                    -- Uncut graph: seq may have gaps — count rows (index-only).
                    SELECT count(*)
                      INTO v_events_7d
                      FROM public.journal_event AS j
                     WHERE j.org_id = v_org.org_id
                       AND j.graph_id = v_graph.graph_id
                       AND j.seq >= v_lo;
                END IF;
                v_org_basis := 'recorded_at_probe';
            END IF;

            v_org_events := v_org_events + v_events_7d;
        END LOOP;

        -- Per-org stored bytes: the write-time measurement ledger (#12762).
        SELECT coalesce(pg_catalog.sum(mr.postgres_bytes_written), 0)
          INTO v_stored_bytes
          FROM public.metering_records AS mr
         WHERE mr.org_id = v_org.org_id;
        v_stored_bytes := coalesce(v_stored_bytes, 0);

        v_events_deu := round(v_org_events::numeric / 125000::numeric, 6);
        v_storage_deu := round(v_stored_bytes::numeric / 10737418240::numeric, 6);
        v_deu := greatest(v_events_deu, v_storage_deu);

        -- Materially active (#17956): an org must have real 7d journal activity.
        v_material := v_org_events >= v_material_min_events;

        v_org_rows := v_org_rows || pg_catalog.jsonb_build_array(
            pg_catalog.jsonb_build_object(
                'org_id', v_org.org_id,
                'journal_events_7d', v_org_events,
                'stored_bytes', v_stored_bytes,
                'events_deu', v_events_deu,
                'storage_deu', v_storage_deu,
                'deu', v_deu,
                'basis', v_org_basis,
                'material', v_material));
        v_touched_orgs := v_touched_orgs + 1;
        v_active_orgs := v_active_orgs + 1;
        IF v_material THEN
            v_material_active_orgs := v_material_active_orgs + 1;
        END IF;
        v_events_total := v_events_total + v_org_events;
        v_stored_total := v_stored_total + v_stored_bytes;
        v_deu_total := v_deu_total + v_deu;
    END LOOP;

    RETURN pg_catalog.jsonb_build_object(
        'captured_at', pg_catalog.now(),
        'window_days', 7,
        'active_orgs_7d', v_touched_orgs,
        'touched_orgs_7d', v_touched_orgs,
        'material_active_orgs_7d', v_material_active_orgs,
        'journal_events_7d_total', v_events_total,
        'stored_bytes_total', v_stored_total,
        'deu_total', round(v_deu_total, 6),
        'orgs', v_org_rows,
        'journal_events_7d_basis',
            CASE WHEN v_any_probe THEN 'recorded_at_probe' ELSE 'seq_delta' END,
        'database_bytes', v_db_bytes,
        'journal_event_total_bytes', v_journal_bytes,
        'journal_event_live_rows', v_journal_rows,
        'journal_event_seq_scans', v_seq_scans,
        'journal_event_idx_scans', v_idx_scans,
        'postgres_cache_hit_ratio', v_cache_ratio,
        'postgres_blks_hit', v_blks_hit,
        'postgres_blks_read', v_blks_read,
        'postgres_stats_reset', v_stats_reset,
        'calibration', pg_catalog.jsonb_build_object(
            'events_per_deu', 125000,
            'storage_bytes_per_deu', 10737418240::bigint,
            'material_min_events_7d', v_material_min_events,
            'formula',
            'DEU(org) = greatest(journal_events_7d / 125000, stored_bytes / 10737418240)'));
END;
$$;

REVOKE ALL ON FUNCTION public.capacity_census()
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.capacity_census()
    TO service_role;
