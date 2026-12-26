-- Assertion suite for migration 20261226000000 (#17427): capacity_census().
--
-- Runs against the REAL SQL function on PGlite (the harness applies every
-- migration first). Every check RAISEs on failure; the harness is
-- ON_ERROR_STOP. Covers:
--   1. active-org (7d) detection from the small control tables;
--   2. per-graph 7d event counting via PRIMARY-KEY probes (cursor-cut graph AND
--      uncut graph with no record_cursor row);
--   3. the calibrated DEU formula (125000 events / 10 GiB — NOT 1,000/7d);
--   4. the returned telemetry shape (cache hit ratio key, DB size fields,
--      calibration constants);
--   5. service_role-only grants;
--   6. planner proof that the journal probes are INDEX scans, never a Seq Scan.

-- ── Seed: three active orgs + one stale org ─────────────────────────────────
INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('17427-heavy',  '17427-heavy',  'org_17427-heavy'),
    ('17427-bright', '17427-bright', 'org_17427-bright'),
    ('17427-quiet',  '17427-quiet',  'org_17427-quiet'),
    ('17427-stale',  '17427-stale',  'org_17427-stale')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, namespace) VALUES
    ('g_17427_heavy',  '17427-heavy',  'default', 'org_17427-heavy_default'),
    ('g_17427_bright', '17427-bright', 'default', 'org_17427-bright_default'),
    ('g_17427_quiet',  '17427-quiet',  'default', 'org_17427-quiet_default'),
    ('g_17427_stale',  '17427-stale',  'default', 'org_17427-stale_default')
ON CONFLICT (id) DO NOTHING;

-- heavy: cursor + metering touch now(); a snapshot from 8 days ago records
-- seq=2, so seq_delta = 4 - 2 = 2. The two newer rows carry BACKDATED
-- recorded_at (the event ts is caller-supplied) to prove the seq-delta basis is
-- immune to recorded_at: a recorded_at-only census would read 0 here.
INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload, recorded_at) VALUES
    ('17427-heavy', 'g_17427_heavy', 1, 'PointAdded', '{}'::jsonb, now() - interval '10 days'),
    ('17427-heavy', 'g_17427_heavy', 2, 'PointAdded', '{}'::jsonb, now() - interval '9 days'),
    ('17427-heavy', 'g_17427_heavy', 3, 'PointAdded', '{}'::jsonb, now() - interval '30 days'),
    ('17427-heavy', 'g_17427_heavy', 4, 'PointAdded', '{}'::jsonb, now() - interval '30 days');

-- bright: NO record_cursor row (uncut graph), NO snapshot -> recorded_at
-- fallback basis (PK binary search + index-only count); 4 of 5 rows inside the
-- window; 0 stored bytes.
INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload, recorded_at) VALUES
    ('17427-bright', 'g_17427_bright', 1, 'PointAdded', '{}'::jsonb, now() - interval '8 days'),
    ('17427-bright', 'g_17427_bright', 2, 'PointAdded', '{}'::jsonb, now() - interval '6 days'),
    ('17427-bright', 'g_17427_bright', 3, 'PointAdded', '{}'::jsonb, now() - interval '4 days'),
    ('17427-bright', 'g_17427_bright', 4, 'PointAdded', '{}'::jsonb, now() - interval '2 days'),
    ('17427-bright', 'g_17427_bright', 5, 'PointAdded', '{}'::jsonb, now() - interval '1 hour');

-- quiet: active cursor, empty journal -> 0 events, 0 DEU.
-- stale: all rows older than 7d and stale control rows -> NOT active.
INSERT INTO public.journal_event (org_id, graph_id, seq, event_type, payload, recorded_at) VALUES
    ('17427-stale', 'g_17427_stale', 1, 'PointAdded', '{}'::jsonb, now() - interval '9 days');

INSERT INTO public.record_cursor (org_id, graph_id, seq, mode, updated_at) VALUES
    ('17427-heavy', 'g_17427_heavy', 4, 'active', now()),
    ('17427-quiet', 'g_17427_quiet', 0, 'seeded', now()),
    ('17427-stale', 'g_17427_stale', 1, 'active', now() - interval '10 days')
ON CONFLICT (org_id, graph_id) DO UPDATE SET seq = EXCLUDED.seq,
    mode = EXCLUDED.mode, updated_at = EXCLUDED.updated_at;

INSERT INTO public.capacity_census_snapshot (org_id, graph_id, seq, captured_at) VALUES
    ('17427-heavy', 'g_17427_heavy', 2, now() - interval '8 days'),
    ('17427-quiet', 'g_17427_quiet', 0, now() - interval '8 days')
ON CONFLICT (org_id, graph_id, captured_at) DO NOTHING;

INSERT INTO public.metering_records
    (org_id, period, period_start, period_end, write_ops, postgres_bytes_written,
     updated_at)
VALUES
    ('17427-heavy',  '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 10737418240, now()),
    ('17427-bright', '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now()),
    ('17427-quiet',  '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 0, 0, now() - interval '10 days'),
    ('17427-stale',  '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now() - interval '10 days')
ON CONFLICT (org_id, period_start) DO UPDATE SET
    postgres_bytes_written = EXCLUDED.postgres_bytes_written,
    updated_at = EXCLUDED.updated_at;

DO $$
DECLARE
    r          jsonb;
    heavy      jsonb;
    bright     jsonb;
    quiet      jsonb;
    stale_row  jsonb;
    plan_text  text;
    expected_heavy_deu numeric;
BEGIN
    r := public.capacity_census();

    -- ── 1. Shape ────────────────────────────────────────────────────────
    IF r IS NULL OR jsonb_typeof(r) <> 'object' THEN
        RAISE EXCEPTION '#17427: capacity_census did not return a jsonb object: %', r;
    END IF;
    IF (r ->> 'active_orgs_7d')::int <> 3 THEN
        RAISE EXCEPTION '#17427: active_orgs_7d is % (expected 3: heavy, bright, quiet)',
            r ->> 'active_orgs_7d';
    END IF;
    IF (r ->> 'journal_events_7d_total')::bigint <> 6 THEN
        RAISE EXCEPTION '#17427: journal_events_7d_total is % (expected 2 + 4 = 6)',
            r ->> 'journal_events_7d_total';
    END IF;
    IF (r ->> 'stored_bytes_total')::bigint <> 10737418240 THEN
        RAISE EXCEPTION '#17427: stored_bytes_total is % (expected 10 GiB)',
            r ->> 'stored_bytes_total';
    END IF;

    -- ── 2. Per-org values ───────────────────────────────────────────────
    SELECT o INTO heavy  FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17427-heavy';
    SELECT o INTO bright FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17427-bright';
    SELECT o INTO quiet  FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17427-quiet';
    SELECT o INTO stale_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17427-stale';

    IF heavy IS NULL OR bright IS NULL OR quiet IS NULL THEN
        RAISE EXCEPTION '#17427: an active org is missing from orgs: %', r -> 'orgs';
    END IF;
    IF stale_row IS NOT NULL THEN
        RAISE EXCEPTION '#17427: stale org leaked into active orgs: %', stale_row;
    END IF;

    IF (heavy ->> 'journal_events_7d')::bigint <> 2 THEN
        RAISE EXCEPTION '#17427: heavy journal_events_7d is % (expected 2)',
            heavy ->> 'journal_events_7d';
    END IF;
    IF (bright ->> 'journal_events_7d')::bigint <> 4 THEN
        RAISE EXCEPTION '#17427: bright (uncut graph) journal_events_7d is % (expected 4)',
            bright ->> 'journal_events_7d';
    END IF;
    IF (quiet ->> 'journal_events_7d')::bigint <> 0 THEN
        RAISE EXCEPTION '#17427: quiet (empty graph) journal_events_7d is % (expected 0)',
            quiet ->> 'journal_events_7d';
    END IF;
    -- Basis: heavy/quiet used the exact seq-delta snapshot; bright fell back to
    -- the recorded_at PK probe, so the aggregate basis reports the fallback.
    IF heavy ->> 'basis' <> 'seq_delta' THEN
        RAISE EXCEPTION '#17427: heavy basis is % (expected seq_delta)',
            heavy ->> 'basis';
    END IF;
    IF bright ->> 'basis' <> 'recorded_at_probe' THEN
        RAISE EXCEPTION '#17427: bright basis is % (expected recorded_at_probe)',
            bright ->> 'basis';
    END IF;
    IF r ->> 'journal_events_7d_basis' <> 'recorded_at_probe' THEN
        RAISE EXCEPTION '#17427: aggregate basis is % (expected recorded_at_probe)',
            r ->> 'journal_events_7d_basis';
    END IF;
    IF (heavy ->> 'stored_bytes')::bigint <> 10737418240 THEN
        RAISE EXCEPTION '#17427: heavy stored_bytes is % (expected 10 GiB)',
            heavy ->> 'stored_bytes';
    END IF;

    -- ── 3. Calibrated formula (NOT the obsolete 1,000 writes/7d) ────────
    -- Asserted as exact arithmetic against 125000 / 10 GiB: a mutant swapping
    -- the event denominator to 1,000 reds here.
    expected_heavy_deu := greatest(round(2::numeric / 125000::numeric, 6), 1.0);
    IF (heavy ->> 'deu')::numeric <> expected_heavy_deu THEN
        RAISE EXCEPTION '#17427: heavy DEU is % (expected % = max(2/125000, 10GiB/10GiB)); '
            'the obsolete 1000/7d formula would read %',
            heavy ->> 'deu', expected_heavy_deu, round(2::numeric / 1000::numeric, 6);
    END IF;
    IF (heavy ->> 'events_deu')::numeric <> round(2::numeric / 125000::numeric, 6) THEN
        RAISE EXCEPTION '#17427: heavy events_deu is % (expected 2/125000)',
            heavy ->> 'events_deu';
    END IF;
    IF (heavy ->> 'storage_deu')::numeric <> 1.0 THEN
        RAISE EXCEPTION '#17427: heavy storage_deu is % (expected 1.0)',
            heavy ->> 'storage_deu';
    END IF;
    IF (bright ->> 'events_deu')::numeric <> round(4::numeric / 125000::numeric, 6) THEN
        RAISE EXCEPTION '#17427: bright events_deu is % (expected 4/125000)',
            bright ->> 'events_deu';
    END IF;
    IF (bright ->> 'deu')::numeric <> round(4::numeric / 125000::numeric, 6) THEN
        RAISE EXCEPTION '#17427: bright DEU is % (expected 4/125000)',
            bright ->> 'deu';
    END IF;
    IF (r ->> 'deu_total')::numeric
       <> round(1.0 + round(4::numeric / 125000::numeric, 6), 6) THEN
        RAISE EXCEPTION '#17427: deu_total is % (expected 1.0 + 4/125000)',
            r ->> 'deu_total';
    END IF;

    -- ── 4. Telemetry fields the tripwire consumes ───────────────────────
    IF (r ->> 'database_bytes')::bigint <= 0 THEN
        RAISE EXCEPTION '#17427: database_bytes is missing/non-positive: %',
            r ->> 'database_bytes';
    END IF;
    IF (r ->> 'journal_event_total_bytes')::bigint <= 0 THEN
        RAISE EXCEPTION '#17427: journal_event_total_bytes is non-positive: %',
            r ->> 'journal_event_total_bytes';
    END IF;
    IF NOT (r ? 'journal_event_live_rows')
       OR (r ->> 'journal_event_live_rows') IS NULL THEN
        RAISE EXCEPTION '#17427: journal_event_live_rows is missing: %', r;
    END IF;
    IF NOT (r ? 'postgres_cache_hit_ratio') THEN
        RAISE EXCEPTION '#17427: postgres_cache_hit_ratio key is missing: %', r;
    END IF;
    IF (r -> 'calibration' ->> 'events_per_deu')::int <> 125000
       OR (r -> 'calibration' ->> 'storage_bytes_per_deu')::bigint <> 10737418240 THEN
        RAISE EXCEPTION '#17427: calibration constants drifted: %', r -> 'calibration';
    END IF;

    -- ── 5. service_role only (census + sample + snapshot table) ─────────
    IF pg_catalog.has_function_privilege('anon', 'public.capacity_census()', 'EXECUTE')
       OR pg_catalog.has_function_privilege('authenticated',
                                            'public.capacity_census()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17427: capacity_census is callable by a customer role';
    END IF;
    IF NOT pg_catalog.has_function_privilege('service_role',
                                             'public.capacity_census()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17427: capacity_census is NOT callable by service_role';
    END IF;
    IF pg_catalog.has_function_privilege('anon',
                                         'public.capacity_census_sample()', 'EXECUTE')
       OR pg_catalog.has_function_privilege(
           'authenticated', 'public.capacity_census_sample()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17427: capacity_census_sample is callable by a customer role';
    END IF;
    IF NOT pg_catalog.has_function_privilege(
           'service_role', 'public.capacity_census_sample()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17427: capacity_census_sample is NOT callable by service_role';
    END IF;
    IF pg_catalog.has_table_privilege('anon', 'public.capacity_census_snapshot', 'SELECT')
       OR pg_catalog.has_table_privilege(
           'authenticated', 'public.capacity_census_snapshot', 'SELECT') THEN
        RAISE EXCEPTION '#17427: capacity_census_snapshot is readable by a customer role';
    END IF;

    -- ── 5b. The sample RPC records current seqs and prunes old rows ─────
    r := public.capacity_census_sample();
    IF r IS NULL OR (r ->> 'graphs')::int < 4 THEN
        RAISE EXCEPTION '#17427: capacity_census_sample did not sample every graph: %', r;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.capacity_census_snapshot s
         WHERE s.org_id = '17427-heavy' AND s.graph_id = 'g_17427_heavy'
           AND s.seq = 4 AND s.captured_at > now() - interval '1 hour') THEN
        RAISE EXCEPTION '#17427: sample did not record the heavy graph current seq';
    END IF;

    -- ── 6. No sequential scan on journal_event (planner proof) ──────────
    -- The newest-position probe and the boundary point-lookup probe must both
    -- be INDEX scans on journal_event's primary key. enable_seqscan is
    -- disabled ONLY for the plan check: on a 4-row fixture the planner would
    -- otherwise prefer a seq scan, which proves nothing about production
    -- (5.5 GB) where the index is the only affordable plan.
    SET enable_seqscan = off;
    -- EXPLAIN FORMAT JSON returns ONE row, so INTO captures the whole plan.
    EXECUTE $p$EXPLAIN (FORMAT JSON)
        SELECT j.seq, j.recorded_at FROM public.journal_event j
         WHERE j.org_id = '17427-heavy' AND j.graph_id = 'g_17427_heavy'
         ORDER BY j.seq DESC LIMIT 1$p$ INTO plan_text;
    IF plan_text NOT LIKE '%"Node Type": "Index%Scan"%'
       OR plan_text NOT LIKE '%journal_event%'
       OR plan_text LIKE '%"Node Type": "Seq Scan"%' THEN
        RAISE EXCEPTION '#17427: newest-position probe is not an index scan: %',
            plan_text;
    END IF;

    EXECUTE $p$EXPLAIN (FORMAT JSON)
        SELECT j.recorded_at FROM public.journal_event j
         WHERE j.org_id = '17427-heavy' AND j.graph_id = 'g_17427_heavy'
           AND j.seq = 2$p$ INTO plan_text;
    IF plan_text NOT LIKE '%"Node Type": "Index%Scan"%'
       OR plan_text NOT LIKE '%journal_event%'
       OR plan_text LIKE '%"Node Type": "Seq Scan"%' THEN
        RAISE EXCEPTION '#17427: boundary point-lookup probe is not an index scan: %',
            plan_text;
    END IF;
END $$;

-- ── Cleanup: use the tenant-erasure purge GUC for this suite's own rows ─────
RESET enable_seqscan;
SET app.record_journal_purge = 'on';
DELETE FROM public.journal_event
 WHERE org_id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
RESET app.record_journal_purge;
DELETE FROM public.capacity_census_snapshot
 WHERE org_id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
DELETE FROM public.record_cursor
 WHERE org_id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
DELETE FROM public.metering_records
 WHERE org_id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
DELETE FROM public.graphs
 WHERE org_id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
DELETE FROM public.organizations
 WHERE id IN ('17427-heavy', '17427-bright', '17427-quiet', '17427-stale');
