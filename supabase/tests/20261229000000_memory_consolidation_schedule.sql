-- Assertion suite for migration 20261229000000 (#17642, #16956):
-- public.memory_consolidation_schedule + claim/complete RPCs.
--
-- Runs against the REAL SQL functions on PGlite (the harness applies every
-- migration first). Every check RAISEs on failure; the harness is
-- ON_ERROR_STOP. Covers:
--   1. argument validation (token/ttl/window/outcome);
--   2. graph listing + namespace identity revalidation at claim;
--   3. first claim is due immediately, live lease refuses a second worker,
--      expired lease is reclaimable (interrupted work retried);
--   4. fenced completion: a replaced worker's stale token is refused with no
--      row change; the current token completes;
--   5. next-due = now + window; not_due before the window; a graph due several
--      windows late is claimed ONCE and reports coalesced_windows;
--   6. outcome recording separate from applied changes: completed_empty vs
--      failed/capped, attempts reset only on a completed scheduling pass;
--   7. service_role-only grants + RLS enabled.

-- ── Seed: one org, two active graphs + one deleted graph ────────────────────
INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('sched-17642', 'sched-17642', 'org_sched-17642')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_sched_a', 'sched-17642', 'default', 'default', 'org_sched_a', 'active'),
    ('g_sched_b', 'sched-17642', 'second', 'custom', 'org_sched_b', 'active'),
    ('g_sched_c', 'sched-17642', 'third', 'custom', 'org_sched_c', 'active'),
    ('g_sched_deleted', 'sched-17642', 'gone', 'custom', 'org_sched_deleted', 'deleted')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0   timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    r    jsonb;
    rows public.memory_consolidation_schedule%ROWTYPE;
    n    integer;
BEGIN
    -- ── 1. Argument validation ──────────────────────────────────────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', '',
        300, 86400, t0);
    IF r ->> 'reason' <> 'missing_claim_token' OR (r ->> 'claimed')::boolean THEN
        RAISE EXCEPTION '#17642: empty claim token must be refused: %', r;
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        0, 86400, t0);
    IF r ->> 'reason' <> 'invalid_ttl_seconds' THEN
        RAISE EXCEPTION '#17642: ttl=0 must be invalid: %', r;
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        300, 10, t0);
    IF r ->> 'reason' <> 'invalid_window_seconds' THEN
        RAISE EXCEPTION '#17642: window=10 must be invalid: %', r;
    END IF;

    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-a', 'not-an-outcome',
        NULL, 86400, NULL, false, t0);
    IF r ->> 'reason' <> 'invalid_outcome' THEN
        RAISE EXCEPTION '#17642: unknown outcome must be refused: %', r;
    END IF;

    -- ── 2. Graph listing + identity revalidation ────────────────────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_missing', 'org_missing', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF r ->> 'reason' <> 'graph_unlisted' THEN
        RAISE EXCEPTION '#17642: unknown graph must be graph_unlisted: %', r;
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_deleted', 'org_sched_deleted', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF r ->> 'reason' <> 'graph_unlisted' THEN
        RAISE EXCEPTION '#17642: deleted graph must be graph_unlisted: %', r;
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_WRONG', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF r ->> 'reason' <> 'identity_mismatch' THEN
        RAISE EXCEPTION '#17642: wrong namespace must be identity_mismatch: %', r;
    END IF;

    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE graph_id = 'g_sched_a';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17642: a refused first claim must not seed a row (found %)', n;
    END IF;

    -- ── 3. First claim is due immediately; live lease refuses another ───
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF NOT (r ->> 'claimed')::boolean THEN
        RAISE EXCEPTION '#17642: first claim must succeed: %', r;
    END IF;
    IF (r ->> 'attempt')::int <> 1 OR (r ->> 'coalesced_windows')::int <> 0 THEN
        RAISE EXCEPTION '#17642: first claim must be attempt 1 with 0 coalesced: %', r;
    END IF;
    IF (r ->> 'lease_expires_at')::timestamptz <> t0 + interval '300 seconds' THEN
        RAISE EXCEPTION '#17642: lease expiry wrong: %', r ->> 'lease_expires_at';
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-2', 'tok-b',
        300, 86400, t0 + interval '60 seconds');
    IF r ->> 'reason' <> 'lease_held' THEN
        RAISE EXCEPTION '#17642: live lease must hold the second worker: %', r;
    END IF;

    -- ── 4. Expired lease is reclaimable; the replaced worker is fenced ──
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-2', 'tok-b',
        300, 86400, t0 + interval '301 seconds');
    IF NOT (r ->> 'claimed')::boolean OR (r ->> 'attempt')::int <> 2 THEN
        RAISE EXCEPTION '#17642: expired lease must be reclaimable as attempt 2: %', r;
    END IF;

    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-a', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '302 seconds');
    IF (r ->> 'completed')::boolean OR r ->> 'reason' <> 'stale_claim' THEN
        RAISE EXCEPTION '#17642: replaced worker completion must be stale_claim: %', r;
    END IF;

    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF rows.claim_token <> 'tok-b' OR rows.last_outcome IS NOT NULL THEN
        RAISE EXCEPTION '#17642: stale completion must not change the row: %', row_to_json(rows);
    END IF;

    -- ── 5. Completed pass advances due by window; not_due before it ─────
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-b', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '302 seconds');
    IF NOT (r ->> 'completed')::boolean
       OR (r ->> 'next_due_at')::timestamptz <> t0 + interval '302 seconds' + interval '86400 seconds' THEN
        RAISE EXCEPTION '#17642: completion must set next due = now + window: %', r;
    END IF;
    IF (r ->> 'attempts')::int <> 0 THEN
        RAISE EXCEPTION '#17642: completed pass must reset attempts: %', r;
    END IF;

    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF rows.last_outcome <> 'completed_empty' OR rows.last_applied
       OR rows.last_completed_at <> t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: completed_empty outcome not recorded separately: %', row_to_json(rows);
    END IF;

    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-c',
        300, 86400, t0 + interval '3600 seconds');
    IF r ->> 'reason' <> 'not_due' THEN
        RAISE EXCEPTION '#17642: claim before due must be not_due: %', r;
    END IF;

    -- ── 6. Coalesced missed windows (3 whole windows past due) ──────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-d',
        300, 86400, t0 + interval '302 seconds' + interval '4 days');
    IF NOT (r ->> 'claimed')::boolean OR (r ->> 'coalesced_windows')::int <> 3 THEN
        RAISE EXCEPTION '#17642: 3 whole windows past due must coalesce into one claim: %', r;
    END IF;

    -- ── 7. Failed outcome keeps attempts, uses retry, does not mark completed ─
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-d', 'failed',
        'graph_timeout', 86400, 900, false, t0 + interval '302 seconds' + interval '4 days');
    IF NOT (r ->> 'completed')::boolean OR (r ->> 'attempts')::int <> 1 THEN
        RAISE EXCEPTION '#17642: failed completion must keep attempts: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF rows.last_outcome <> 'failed' OR rows.last_error_class <> 'graph_timeout'
       OR rows.due_at <> t0 + interval '302 seconds' + interval '4 days' + interval '900 seconds'
       OR rows.last_completed_at <> t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: failed outcome/retry/due state wrong: %', row_to_json(rows);
    END IF;

    -- ── 8. Capped pass resets attempts and does not advance last_completed_at
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-e',
        300, 86400, t0 + interval '302 seconds' + interval '4 days' + interval '900 seconds');
    IF NOT (r ->> 'claimed')::boolean OR (r ->> 'attempt')::int <> 2 THEN
        RAISE EXCEPTION '#17642: retry claim after failure must be attempt 2: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-e', 'capped',
        NULL, 86400, NULL, false, t0 + interval '302 seconds' + interval '4 days' + interval '1000 seconds');
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF rows.last_outcome <> 'capped' OR rows.attempts <> 0
       OR rows.last_completed_at <> t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: capped outcome must not look like a completed pass: %', row_to_json(rows);
    END IF;

    -- ── 9. Completion identity mismatch clears the claim, refuses outcome ─
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_b', 'org_sched_b', 'worker-1', 'tok-b1',
        300, 86400, t0);
    IF NOT (r ->> 'claimed')::boolean THEN
        RAISE EXCEPTION '#17642: graph B first claim must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_b', 'org_other', 'tok-b1', 'completed_observed',
        NULL, 86400, NULL, true, t0 + interval '1 minute');
    IF (r ->> 'completed')::boolean OR r ->> 'reason' <> 'identity_mismatch' THEN
        RAISE EXCEPTION '#17642: completion namespace mismatch must refuse: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_b';
    IF rows.claim_token IS NOT NULL OR rows.lease_expires_at IS NOT NULL
       OR rows.last_outcome IS NOT NULL THEN
        RAISE EXCEPTION '#17642: identity mismatch must clear claim without recording outcome: %', row_to_json(rows);
    END IF;

    -- ── 10. Applied flag records separately (observation passes false) ──
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_b', 'org_sched_b', 'worker-1', 'tok-b2',
        300, 86400, t0 + interval '2 minutes');
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_b', 'org_sched_b', 'tok-b2', 'completed_observed',
        NULL, 86400, NULL, true, t0 + interval '3 minutes');
    IF NOT (r ->> 'completed')::boolean OR NOT (r ->> 'applied')::boolean THEN
        RAISE EXCEPTION '#17642: applied flag must round-trip on completion: %', r;
    END IF;

    -- ── 11. Same-token renewal extends the lease without a new attempt ───
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0);
    IF NOT (r ->> 'claimed')::boolean OR (r ->> 'attempt')::int <> 1 THEN
        RAISE EXCEPTION '#17642: fixture claim on graph C must succeed: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0 + interval '200 seconds');
    IF NOT (r ->> 'claimed')::boolean OR NOT (r ->> 'renewed')::boolean
       OR (r ->> 'lease_expires_at')::timestamptz <> t0 + interval '500 seconds'
       OR (r ->> 'attempt')::int <> 1 THEN
        RAISE EXCEPTION '#17642: same-token renewal must extend lease without attempt: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_c', 'org_sched_c', 'worker-2', 'tok-other',
        300, 86400, t0 + interval '450 seconds');
    IF r ->> 'reason' <> 'lease_held' THEN
        RAISE EXCEPTION '#17642: renewed lease must still hold other workers: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_c', 'org_sched_c', 'worker-2', 'tok-other',
        300, 86400, t0 + interval '501 seconds');
    IF NOT (r ->> 'claimed')::boolean OR (r ->> 'attempt')::int <> 2 THEN
        RAISE EXCEPTION '#17642: takeover after renewed lease expiry must be attempt 2: %', r;
    END IF;

    -- ── 12. Grants: service_role only; RLS enabled ──────────────────────
    IF NOT (SELECT relrowsecurity FROM pg_class
             WHERE oid = 'public.memory_consolidation_schedule'::regclass) THEN
        RAISE EXCEPTION '#17642: RLS must be enabled on memory_consolidation_schedule';
    END IF;
    IF has_table_privilege('anon', 'public.memory_consolidation_schedule', 'SELECT')
       OR has_table_privilege('authenticated', 'public.memory_consolidation_schedule', 'SELECT')
       OR NOT has_table_privilege('service_role', 'public.memory_consolidation_schedule', 'SELECT') THEN
        RAISE EXCEPTION '#17642: table grants must be service_role only';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname IN ('claim_memory_consolidation_window',
                             'complete_memory_consolidation_window')
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
                OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17642: RPC grants must be service_role only';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_schedule WHERE org_id = 'sched-17642';
DELETE FROM public.graphs WHERE org_id = 'sched-17642';
DELETE FROM public.organizations WHERE id = 'sched-17642';
