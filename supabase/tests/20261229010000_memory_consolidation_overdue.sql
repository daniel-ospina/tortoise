-- Assertion suite for migration 20261229010000 (#17644, #16956):
-- public.flag_memory_consolidation_overdue on top of 20261229000000.
--
-- NULL-safe assertions: IS DISTINCT FROM, JSON booleans via -> (not ->>),
-- required-field checks and FOUND after SELECTs. Covers:
--   1. argument validation (owner, window);
--   2. not_scheduled / identity_mismatch / lease_held refusals;
--   3. observed_in_window refusal (an outcome inside the trailing window is
--      coverage, not overdue);
--   4. not_yet_overdue: ONE FULL WINDOW PAST DUE is required — a due instant
--      only just reached (or within window of it) is refused;
--   5. after one full window past due: flag persists owner + count and
--      increments once per window (already_flagged on repeat in same window);
--   6. a new window after another full silent window flags again;
--   7. service_role-only grants.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('sched-17644', 'sched-17644', 'org_sched-17644'),
    ('sched-17644-del', 'sched-17644-del', 'org_sched-17644-del')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_sched_ov', 'sched-17644', 'default', 'default', 'org_sched_ov', 'active'),
    ('g_sched_ov_del', 'sched-17644-del', 'default', 'default', 'org_sched_ov_del', 'active')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0 timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    r  jsonb;
    row public.memory_consolidation_schedule%ROWTYPE;
    v_due timestamptz;
    v_due_plus_window timestamptz;
BEGIN
    -- ── 1. Argument validation ───────────────────────────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', '', 86400, t0);
    IF r IS NULL OR jsonb_typeof(r) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '#17644: receipt must be a jsonb object: %', r;
    END IF;
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_owner' THEN
        RAISE EXCEPTION '#17644: empty owner must be refused: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 10, t0);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'invalid_window_seconds' THEN
        RAISE EXCEPTION '#17644: window=10 must be invalid: %', r;
    END IF;

    -- ── 2. Refusals: not scheduled / identity / lease ────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 86400, t0);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_scheduled' THEN
        RAISE EXCEPTION '#17644: unscheduled row must be not_scheduled: %', r;
    END IF;

    -- Seed a due row and claim it (live lease).
    r := public.claim_memory_consolidation_window(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'w1', 'tok-1', 600, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17644: fixture claim must succeed: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_WRONG', 'operator:team', 86400, t0 + interval '1 minute');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch' THEN
        RAISE EXCEPTION '#17644: wrong namespace must be identity_mismatch: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 86400, t0 + interval '1 minute');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17644: live lease must block overdue flag: %', r;
    END IF;

    -- ── 3. Observed inside the trailing window is coverage, not overdue ──
    r := public.complete_memory_consolidation_window(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'tok-1', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '2 minutes');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17644: fixture completion must succeed: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team',
        86400, t0 + interval '2 minutes' + interval '1 hour');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'observed_in_window' THEN
        RAISE EXCEPTION '#17644: observed window must refuse overdue flag: %', r;
    END IF;

    -- ── 4. One full window PAST DUE is required ─────────────────────────
    SELECT due_at INTO v_due FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17644' AND graph_id = 'g_sched_ov';
    v_due_plus_window := v_due + interval '86400 seconds';

    -- Due only just reached (exactly at due_at): NOT overdue yet.
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team', 86400, v_due);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_yet_overdue'
       OR (r ->> 'due_at')::timestamptz IS DISTINCT FROM v_due
       OR (r ->> 'overdue_after')::timestamptz IS DISTINCT FROM v_due_plus_window THEN
        RAISE EXCEPTION '#17644: due-at with no full window past must be not_yet_overdue: %', r;
    END IF;

    -- Within the window after due (30 minutes past due): still NOT overdue.
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:team',
        86400, v_due + interval '30 minutes');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_yet_overdue' THEN
        RAISE EXCEPTION '#17644: 30m past due must be not_yet_overdue: %', r;
    END IF;

    -- ── 5. At EXACTLY one full window past due the flag fires, once ─────
    -- Equality is overdue: due_at == window_start (due_at + window == now).
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:epistemic-team',
        86400, v_due_plus_window);
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'overdue') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'owner') IS DISTINCT FROM 'operator:epistemic-team'
       OR (r ->> 'overdue_count') IS DISTINCT FROM '1' THEN
        RAISE EXCEPTION '#17644: first overdue flag at exact due+window wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17644' AND graph_id = 'g_sched_ov';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17644: schedule row missing after flag';
    END IF;
    IF row.overdue_owner IS DISTINCT FROM 'operator:epistemic-team'
       OR row.overdue_count IS DISTINCT FROM 1
       OR row.overdue_flagged_at IS NULL THEN
        RAISE EXCEPTION '#17644: durable overdue state wrong: %', row_to_json(row);
    END IF;

    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:other',
        86400, v_due_plus_window + interval '2 hours');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'already_flagged'
       OR (r ->> 'overdue_count') IS DISTINCT FROM '1'
       OR (r ->> 'owner') IS DISTINCT FROM 'operator:epistemic-team' THEN
        RAISE EXCEPTION '#17644: same-window repeat must be already_flagged: %', r;
    END IF;

    -- ── 6. Another full silent window flags again ───────────────────────
    r := public.flag_memory_consolidation_overdue(
        'sched-17644', 'g_sched_ov', 'org_sched_ov', 'operator:epistemic-team',
        86400, v_due_plus_window + interval '86400 seconds' + interval '2 seconds');
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'overdue_count') IS DISTINCT FROM '2' THEN
        RAISE EXCEPTION '#17644: next silent window must flag again: %', r;
    END IF;

    -- ── 6b. Active org + active nondeleted default graph required ───────
    UPDATE public.graphs SET deleted_at = t0 WHERE id = 'g_sched_ov_del';
    r := public.flag_memory_consolidation_overdue(
        'sched-17644-del', 'g_sched_ov_del', 'org_sched_ov_del',
        'operator:team', 86400, t0);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: graph.deleted_at alone must be not_eligible: %', r;
    END IF;
    UPDATE public.graphs SET deleted_at = NULL WHERE id = 'g_sched_ov_del';
    UPDATE public.organizations SET deleted_at = t0 WHERE id = 'sched-17644-del';
    r := public.flag_memory_consolidation_overdue(
        'sched-17644-del', 'g_sched_ov_del', 'org_sched_ov_del',
        'operator:team', 86400, t0);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: deleted org must be not_eligible: %', r;
    END IF;
    UPDATE public.organizations SET deleted_at = NULL WHERE id = 'sched-17644-del';
    r := public.flag_memory_consolidation_overdue(
        'sched-17644-del', 'g_sched_ov_del', 'org_sched_ov_del',
        'operator:team', 86400, t0);
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_scheduled' THEN
        RAISE EXCEPTION '#17645: restored org/graph must regain eligibility: %', r;
    END IF;

    -- ── 7. Grants: service_role only ────────────────────────────────────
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

DELETE FROM public.memory_consolidation_schedule WHERE org_id IN ('sched-17644', 'sched-17644-del');
DELETE FROM public.memory_consolidation_eligibility WHERE org_id IN ('sched-17644', 'sched-17644-del');
DELETE FROM public.graphs WHERE org_id IN ('sched-17644', 'sched-17644-del');
DELETE FROM public.organizations WHERE id IN ('sched-17644', 'sched-17644-del');
