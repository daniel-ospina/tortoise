-- Assertion suite for migration 20261231235900 (#17956): material-active orgs.
--
-- Runs against the REAL SQL function on PGlite after every migration is
-- applied. Covers:
--   1. raw active_orgs_7d / touched_orgs_7d keep counting every touched org;
--   2. material_active_orgs_7d counts only orgs with >= 100 journal events/7d
--      (boundary: 100 qualifies, 99 does not; zero-event touched orgs do not);
--   3. lifetime stored_bytes does NOT make an idle org materially active, but
--      it still contributes to deu_total (load arithmetic unchanged);
--   4. per-org `material` flags and calibration constant are exposed;
--   5. grants stay service_role-only and the 2s statement_timeout remains set.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('17956-mat-boundary',  '17956-mat-boundary',  'org_17956-mat-boundary'),
    ('17956-mat-strong',    '17956-mat-strong',    'org_17956-mat-strong'),
    ('17956-trivial-99',    '17956-trivial-99',    'org_17956-trivial-99'),
    ('17956-zero-touch',    '17956-zero-touch',    'org_17956-zero-touch'),
    ('17956-idle-storage',  '17956-idle-storage',  'org_17956-idle-storage'),
    ('17956-stale',         '17956-stale',         'org_17956-stale')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, namespace) VALUES
    ('g_17956_mat_boundary', '17956-mat-boundary', 'default', 'org_17956-mat-boundary_default'),
    ('g_17956_mat_strong',   '17956-mat-strong',   'default', 'org_17956-mat-strong_default'),
    ('g_17956_trivial_99',   '17956-trivial-99',   'default', 'org_17956-trivial-99_default'),
    ('g_17956_zero_touch',   '17956-zero-touch',   'default', 'org_17956-zero-touch_default'),
    ('g_17956_stale',        '17956-stale',        'default', 'org_17956-stale_default')
ON CONFLICT (id) DO NOTHING;

-- Active cursor rows make the seq-delta basis exact without seeding journal
-- rows: snapshot 8d ago at seq=0, current cursor = the 7d event count.
INSERT INTO public.record_cursor (org_id, graph_id, seq, mode, updated_at) VALUES
    ('17956-mat-boundary', 'g_17956_mat_boundary', 100,  'active', now()),
    ('17956-mat-strong',   'g_17956_mat_strong',   1250, 'active', now()),
    ('17956-trivial-99',   'g_17956_trivial_99',   99,   'active', now()),
    ('17956-zero-touch',   'g_17956_zero_touch',   0,    'active', now()),
    ('17956-stale',        'g_17956_stale',        500,  'active', now() - interval '10 days')
ON CONFLICT (org_id, graph_id) DO UPDATE SET seq = EXCLUDED.seq,
    mode = EXCLUDED.mode, updated_at = EXCLUDED.updated_at;

INSERT INTO public.capacity_census_snapshot (org_id, graph_id, seq, captured_at) VALUES
    ('17956-mat-boundary', 'g_17956_mat_boundary', 0, now() - interval '8 days'),
    ('17956-mat-strong',   'g_17956_mat_strong',   0, now() - interval '8 days'),
    ('17956-trivial-99',   'g_17956_trivial_99',   0, now() - interval '8 days'),
    ('17956-zero-touch',   'g_17956_zero_touch',   0, now() - interval '8 days'),
    ('17956-stale',        'g_17956_stale',        0, now() - interval '8 days')
ON CONFLICT (org_id, graph_id, captured_at) DO NOTHING;

-- Idle org with 10 GiB lifetime stored bytes: the largest weight, but zero 7d
-- journal events, so it is NOT materially active while still counting in DEU.
INSERT INTO public.metering_records
    (org_id, period, period_start, period_end, write_ops, postgres_bytes_written,
     updated_at)
VALUES
    ('17956-idle-storage', '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 10737418240, now()),
    ('17956-mat-boundary', '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now() - interval '10 days'),
    ('17956-mat-strong',   '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now() - interval '10 days'),
    ('17956-trivial-99',   '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now() - interval '10 days'),
    ('17956-zero-touch',   '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 0, 0, now() - interval '10 days'),
    ('17956-stale',        '2026-12', '2026-12-01T00:00:00+00:00',
     '2027-01-01T00:00:00+00:00', 1, 0, now() - interval '10 days')
ON CONFLICT (org_id, period_start) DO UPDATE SET
    postgres_bytes_written = EXCLUDED.postgres_bytes_written,
    updated_at = EXCLUDED.updated_at;

DO $$
DECLARE
    r            jsonb;
    boundary_row jsonb;
    strong_row   jsonb;
    trivial_row  jsonb;
    zero_row     jsonb;
    storage_row  jsonb;
    stale_row    jsonb;
    fn_def       text;
BEGIN
    r := public.capacity_census();

    -- ── 1. Raw touched counts preserved ─────────────────────────────────
    IF (r ->> 'active_orgs_7d')::int IS DISTINCT FROM 5 THEN
        RAISE EXCEPTION '#17956: raw active_orgs_7d is % (expected 5 touched orgs)',
            r ->> 'active_orgs_7d';
    END IF;
    IF (r ->> 'touched_orgs_7d')::int IS DISTINCT FROM 5 THEN
        RAISE EXCEPTION '#17956: touched_orgs_7d is % (expected 5)',
            r ->> 'touched_orgs_7d';
    END IF;

    -- ── 2. Materially active count (events >= 100/7d) ───────────────────
    IF (r ->> 'material_active_orgs_7d')::int IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '#17956: material_active_orgs_7d is % (expected 2: 100-event boundary + 1250-event strong)',
            r ->> 'material_active_orgs_7d';
    END IF;
    IF (r -> 'calibration' ->> 'material_min_events_7d')::bigint IS DISTINCT FROM 100 THEN
        RAISE EXCEPTION '#17956: calibration.material_min_events_7d drifted: %',
            r -> 'calibration';
    END IF;

    -- ── 3. Totals still include every touched org (load unchanged) ─────
    IF (r ->> 'journal_events_7d_total')::bigint IS DISTINCT FROM 1449 THEN
        RAISE EXCEPTION '#17956: journal_events_7d_total is % (expected 100+1250+99=1449)',
            r ->> 'journal_events_7d_total';
    END IF;
    IF (r ->> 'stored_bytes_total')::bigint IS DISTINCT FROM 10737418240 THEN
        RAISE EXCEPTION '#17956: stored_bytes_total is % (expected 10 GiB)',
            r ->> 'stored_bytes_total';
    END IF;
    IF (r ->> 'deu_total')::numeric IS DISTINCT FROM 1.011592 THEN
        RAISE EXCEPTION '#17956: deu_total is % (expected 1.011592 = 0.0008 + 0.01 + 0.000792 + 0 + 1.0)',
            r ->> 'deu_total';
    END IF;

    -- ── 4. Per-org material flags ───────────────────────────────────────
    SELECT o INTO boundary_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-mat-boundary';
    SELECT o INTO strong_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-mat-strong';
    SELECT o INTO trivial_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-trivial-99';
    SELECT o INTO zero_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-zero-touch';
    SELECT o INTO storage_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-idle-storage';
    SELECT o INTO stale_row FROM jsonb_array_elements(r -> 'orgs') o
     WHERE o ->> 'org_id' = '17956-stale';

    IF boundary_row IS NULL OR strong_row IS NULL OR trivial_row IS NULL
       OR zero_row IS NULL OR storage_row IS NULL THEN
        RAISE EXCEPTION '#17956: a touched org is missing from orgs: %', r -> 'orgs';
    END IF;
    IF stale_row IS NOT NULL THEN
        RAISE EXCEPTION '#17956: stale org leaked into touched orgs: %', stale_row;
    END IF;

    IF (boundary_row ->> 'material')::boolean IS NOT TRUE THEN
        RAISE EXCEPTION '#17956: 100-event org is not material: %', boundary_row;
    END IF;
    IF (strong_row ->> 'material')::boolean IS NOT TRUE THEN
        RAISE EXCEPTION '#17956: 1250-event org is not material: %', strong_row;
    END IF;
    IF (trivial_row ->> 'material')::boolean IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION '#17956: 99-event org must not be material: %', trivial_row;
    END IF;
    IF (zero_row ->> 'material')::boolean IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION '#17956: zero-event org must not be material: %', zero_row;
    END IF;
    IF (storage_row ->> 'material')::boolean IS DISTINCT FROM FALSE THEN
        RAISE EXCEPTION '#17956: idle storage-only org must not be material: %', storage_row;
    END IF;
    IF (storage_row ->> 'deu')::numeric IS DISTINCT FROM 1.0 THEN
        RAISE EXCEPTION '#17956: idle storage org DEU is % (expected 1.0)',
            storage_row ->> 'deu';
    END IF;

    -- ── 5. Security + timeout contract ──────────────────────────────────
    IF pg_catalog.has_function_privilege('anon', 'public.capacity_census()', 'EXECUTE')
       OR pg_catalog.has_function_privilege(
           'authenticated', 'public.capacity_census()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17956: capacity_census is callable by a customer role';
    END IF;
    IF NOT pg_catalog.has_function_privilege(
           'service_role', 'public.capacity_census()', 'EXECUTE') THEN
        RAISE EXCEPTION '#17956: capacity_census is NOT callable by service_role';
    END IF;
    fn_def := pg_catalog.pg_get_functiondef('public.capacity_census()'::regprocedure);
    IF fn_def NOT LIKE '%statement_timeout%2s%' THEN
        RAISE EXCEPTION '#17956: 2s statement_timeout is missing from capacity_census()';
    END IF;
    IF fn_def NOT LIKE '%search_path%' THEN
        RAISE EXCEPTION '#17956: empty search_path is missing from capacity_census()';
    END IF;
    IF fn_def NOT LIKE '%SECURITY DEFINER%' THEN
        RAISE EXCEPTION '#17956: capacity_census() lost SECURITY DEFINER';
    END IF;
END $$;

-- ── Cleanup: purge this suite's own rows ───────────────────────────────────
DELETE FROM public.capacity_census_snapshot
 WHERE org_id IN ('17956-mat-boundary', '17956-mat-strong', '17956-trivial-99',
                  '17956-zero-touch', '17956-idle-storage', '17956-stale');
DELETE FROM public.record_cursor
 WHERE org_id IN ('17956-mat-boundary', '17956-mat-strong', '17956-trivial-99',
                  '17956-zero-touch', '17956-idle-storage', '17956-stale');
DELETE FROM public.metering_records
 WHERE org_id IN ('17956-mat-boundary', '17956-mat-strong', '17956-trivial-99',
                  '17956-zero-touch', '17956-idle-storage', '17956-stale');
DELETE FROM public.graphs
 WHERE org_id IN ('17956-mat-boundary', '17956-mat-strong', '17956-trivial-99',
                  '17956-zero-touch', '17956-idle-storage', '17956-stale');
DELETE FROM public.organizations
 WHERE id IN ('17956-mat-boundary', '17956-mat-strong', '17956-trivial-99',
              '17956-zero-touch', '17956-idle-storage', '17956-stale');
