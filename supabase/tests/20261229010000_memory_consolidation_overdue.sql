-- Assertion suite for migration 20261229010000 (#17644, #16956):
-- public.flag_memory_consolidation_overdue on top of 20261229000000.
--
-- Runs against the REAL SQL function on PGlite. Every check RAISEs on failure.
-- Covers:
--   1. argument validation (owner, window);
--   2. not_scheduled / identity_mismatch / lease_held refusals;
--   3. observed_in_window refusal (an outcome inside the trailing window is
--      coverage, not overdue);
--   4. overdue flag persists owner + count and increments once per window
--      (already_flagged on repeat inside the same window);
--   5. a new window after another full window of silence flags again;
--   6. service_role-only grants.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('sched-17644', 'sched-17644', 'org_sched-17644')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_sched_ov', 'sched-17644', 'default', 'default', 'org_sched_ov', 'active')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0 timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    r  jsonb;
    row public.memory_consolidation_schedule%ROWTYPE;
BEGIN
    -- ── 1. Argument validation ───────────────────────────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', '', 86400, t0);
    IF r ->> 'reason' <> 'missing_owner' THEN
        RAISE EXCEPTION '#17644: empty owner must be refused: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 10, t0);
    IF r ->> 'reason' <> 'invalid_window_seconds' THEN
        RAISE EXCEPTION '#17644: window=10 must be invalid: %', r;
    END IF;

    -- ── 2. Refusals: not scheduled / identity / lease ────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 86400, t0);
    IF r ->> 'reason' <> 'not_scheduled' THEN
        RAISE EXCEPTION '#17644: unscheduled row must be not_scheduled: %', r;
    END IF;

    -- Seed a due row and claim it (live lease).
    r := public.claim_memory_consolidation_window(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'w1', 'tok-1', 600, 86400, t0);
    IF NOT (r ->> 'claimed')::boolean THEN
        RAISE EXCEPTION '#17644: fixture claim must succeed: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_WRONG', 'operator:team', 86400, t0 + interval '1 minute');
    IF r ->> 'reason' <> 'identity_mismatch' THEN
        RAISE EXCEPTION '#17644: wrong namespace must be identity_mismatch: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 86400, t0 + interval '1 minute');
    IF r ->> 'reason' <> 'lease_held' THEN
        RAISE EXCEPTION '#17644: live lease must block overdue flag: %', r;
    END IF;

    -- ── 3. Observed inside the trailing window is coverage, not overdue ──
    r := public.complete_memory_consolidation_window(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'tok-1', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '2 minutes');
    IF NOT (r ->> 'completed')::boolean THEN
        RAISE EXCEPTION '#17644: fixture completion must succeed: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team',
        86400, t0 + interval '2 minutes' + interval '1 hour');
    IF r ->> 'reason' <> 'observed_in_window' THEN
        RAISE EXCEPTION '#17644: observed window must refuse overdue flag: %', r;
    END IF;

    -- ── 4. After one daily window of silence the flag fires, once ───────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:epistemic-team',
        86400, t0 + interval '2 minutes' + interval '86400 seconds' + interval '1 second');
    IF NOT (r ->> 'flagged')::boolean OR r ->> 'owner' <> 'operator:epistemic-team'
       OR (r ->> 'overdue_count')::int <> 1 THEN
        RAISE EXCEPTION '#17644: first overdue flag wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17644' AND graph_id = 'g_sched_ov';
    IF row.overdue_owner <> 'operator:epistemic-team' OR row.overdue_count <> 1
       OR row.overdue_flagged_at IS NULL THEN
        RAISE EXCEPTION '#17644: durable overdue state wrong: %', row_to_json(row);
    END IF;

    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:other',
        86400, t0 + interval '2 minutes' + interval '86400 seconds' + interval '2 hours');
    IF (r ->> 'flagged')::boolean OR r ->> 'reason' <> 'already_flagged'
       OR (r ->> 'overdue_count')::int <> 1 OR r ->> 'owner' <> 'operator:epistemic-team' THEN
        RAISE EXCEPTION '#17644: same-window repeat must be already_flagged: %', r;
    END IF;

    -- ── 5. Another full silent window flags again ───────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:epistemic-team',
        86400, t0 + interval '2 minutes' + interval '2 days' + interval '2 seconds');
    IF NOT (r ->> 'flagged')::boolean OR (r ->> 'overdue_count')::int <> 2 THEN
        RAISE EXCEPTION '#17644: next silent window must flag again: %', r;
    END IF;

    -- ── 6. Grants: service_role only ────────────────────────────────────
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname = 'flag_memory_consolidation_overdue'
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
                OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17644: flag RPC grants must be service_role only';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_schedule WHERE org_id = 'sched-17644';
DELETE FROM public.graphs WHERE org_id = 'sched-17644';
DELETE FROM public.organizations WHERE id = 'sched-17644';
