-- ============================================================================
-- Migration 20261226000000: capacity_census() — the calibrated hosted-capacity
-- census RPC (#17427)
-- ----------------------------------------------------------------------------
-- WHY THIS EXISTS. The hosted scaling tripwire (`.github/workflows/capacity-watch.yml`)
-- needs one cheap, read-only measurement of where the single hosted deployment sits
-- against the calibrated 1→10→100 power-user path: active orgs (7d), per-org and
-- aggregate calibrated Daniel-equivalent power-user load (DEU), the live Postgres
-- cache hit ratio, and the DB/journal size fields the tripwire reports.
--
-- CALIBRATED DEU (owner decision 2026-12-infra-d1-postgres-memory-vendor,
-- 2026-12-25; live calibration: 1 heavy user = 125k–165k journal events/7d and
-- 11 GB total DB):
--
--     DEU(org) = greatest(journal_events_7d / 125000,
--                         stored_bytes      / 10737418240)   -- 10 GiB
--
-- ⛔ NOT the obsolete `1,000 writes/7d = 1 DEU` estimate (140x too low against the
-- live measurement). The calibration constants ride in the returned payload so a
-- reader can verify the arithmetic without opening this file.
--
-- ⛔ SAFETY — NO FULL-TABLE SEQUENTIAL SCAN ON `public.journal_event` (5.5+ GB).
-- Every journal_event access below is a PRIMARY-KEY probe on
-- `(org_id, graph_id, seq)`:
--   * the graph's newest position: `ORDER BY seq DESC LIMIT 1` (one btree leaf
--     probe, no scan), and
--   * the 7d boundary: a binary search over `[1, max_seq]` issuing O(log N)
--     point lookups on the same PK (recorded_at is monotonic with seq up to
--     in-flight transaction skew — see the residual note below).
-- Everything else reads small control tables (`record_cursor`, `metering_records`,
-- `graphs`) or catalog/stat views (`pg_database_size`, `pg_total_relation_size`,
-- `pg_stat_database`, `pg_stat_user_tables`). The database stays `<200 ms` at the
-- 100-org target because its cost scales with active graphs x log(seq), not rows.
--
-- RESIDUAL (stated, not implied): `recorded_at` defaults to the transaction START
-- time while `seq` follows COMMIT order, so two in-flight transactions can invert
-- the two by a few positions. That moves the 7d boundary by at most the handful of
-- concurrently-committing writes in a sub-second window — immaterial at the
-- 125,000-event calibration scale.
--
-- ACTIVE ORG (7d). An org is active when either small control table says so:
-- `public.record_cursor.updated_at >= now() - 7d` (a record allocation) OR
-- `public.metering_records.updated_at >= now() - 7d` (a write-op increment). Both
-- columns are bumped by the write paths themselves; neither requires reading the
-- journal.
--
-- STORED BYTES PER ORG. `sum(metering_records.postgres_bytes_written)` — the
-- write-time per-org byte measurement from migration 20261114000001 (#12762),
-- accumulated across the org's ledger periods. It excludes index/dead-tuple
-- overhead (database-grain), which is exactly the residual that function already
-- documents as unattributable.
--
-- CACHE HIT RATIO. `pg_stat_database.blks_hit / (blks_hit + blks_read)` for the
-- current database, cumulative since the row's `stats_reset` (PostgreSQL
-- Cumulative Statistics System,
-- https://www.postgresql.org/docs/current/monitoring-stats.html). `stats_reset`
-- rides along so a reader can tell how old the window is.
--
-- TENANCY / GRANTS. This RPC aggregates across EVERY org, so it is service_role
-- ONLY: REVOKE from public/anon/authenticated, GRANT EXECUTE to service_role —
-- the same shape as `public.postgres_storage_footprint()` (#4492) and
-- `public.analytics_events_rows_by_org()` (#4492), which are read-only, aggregate,
-- SECURITY DEFINER functions in this schema. It writes nothing, prices nothing,
-- caps nothing and changes no retention behaviour.
--
-- WHY ONE jsonb VALUE (not a row set): PostgREST silently caps a row LIST at its
-- `db-max-rows`, and a silently short read understates capacity. A single jsonb
-- value cannot be truncated (#4492's decision for the same reason).
--
-- Function-only addition. Re-apply safe (`CREATE OR REPLACE`).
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
    v_events_total  bigint := 0;
    v_stored_total  bigint := 0;
    v_deu_total     numeric := 0;
    v_org_rows      jsonb := '[]'::jsonb;
    v_org           record;
    v_graph         record;
    v_max_seq       bigint;
    v_max_ts        timestamptz;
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

    -- ── 3. Active orgs (7d): small control tables, never the journal ───────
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

        -- Per-graph 7d journal events: PK probes ONLY (no sequential scan).
        FOR v_graph IN
            SELECT g.id AS graph_id
              FROM public.graphs AS g
             WHERE g.org_id = v_org.org_id
             ORDER BY g.id
        LOOP
            -- Newest position: one btree rightmost leaf probe, not a scan.
            SELECT j.seq, j.recorded_at
              INTO v_max_seq, v_max_ts
              FROM public.journal_event AS j
             WHERE j.org_id = v_org.org_id
               AND j.graph_id = v_graph.graph_id
             ORDER BY j.seq DESC
             LIMIT 1;
            IF v_max_seq IS NULL OR v_max_ts < v_cutoff THEN
                CONTINUE;
            END IF;

            -- Binary search the PK for the first seq whose recorded_at is
            -- inside the window: O(log max_seq) point lookups, never a scan.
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
            v_events_7d := greatest(0, v_max_seq - v_lo + 1);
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

        v_org_rows := v_org_rows || pg_catalog.jsonb_build_array(
            pg_catalog.jsonb_build_object(
                'org_id', v_org.org_id,
                'journal_events_7d', v_org_events,
                'stored_bytes', v_stored_bytes,
                'events_deu', v_events_deu,
                'storage_deu', v_storage_deu,
                'deu', v_deu));
        v_active_orgs := v_active_orgs + 1;
        v_events_total := v_events_total + v_org_events;
        v_stored_total := v_stored_total + v_stored_bytes;
        v_deu_total := v_deu_total + v_deu;
    END LOOP;

    RETURN pg_catalog.jsonb_build_object(
        'captured_at', pg_catalog.now(),
        'window_days', 7,
        'active_orgs_7d', v_active_orgs,
        'journal_events_7d_total', v_events_total,
        'stored_bytes_total', v_stored_total,
        'deu_total', round(v_deu_total, 6),
        'orgs', v_org_rows,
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
            'formula',
            'DEU(org) = greatest(journal_events_7d / 125000, stored_bytes / 10737418240)'));
END;
$$;

REVOKE ALL ON FUNCTION public.capacity_census()
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.capacity_census()
    TO service_role;
