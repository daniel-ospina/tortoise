-- Assertion suite for migration 20261229000000 (#17642, #16956; #17645 renewal
-- and eligibility hardening): public.memory_consolidation_schedule + RPCs.
--
-- NULL-safe assertions: IS DISTINCT FROM, JSON booleans via -> (not ->>, so a
-- string "false"/"true" fails), required-field checks and FOUND after SELECTs.
-- Covers:
--   1. argument validation (token/ttl/window/outcome);
--   2. graph eligibility (active nondeleted DEFAULT org/graph/namespace) +
--      namespace identity revalidation at claim;
--   3. first claim due immediately, live lease refuses acquisition, expired
--      lease is reclaimable;
--   4. fenced completion: replaced/expired/completed workers cannot complete;
--   5. next-due = now + window; not_due; coalesced missed windows;
--   6. outcome recording separate from applied changes / attempts reset;
--   7. renewal-only (p_renew_only=true): same live token+owner+identity+lease,
--      no creation/acquisition/attempt; delayed heartbeat after expiry does
--      NOT reacquire; wrong owner/token/expired/completed renewal refused;
--   8. service_role-only grants + RLS enabled (9-arg claim grant signature).

CREATE OR REPLACE FUNCTION pg_temp.assert_receipt(r jsonb, label text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF r IS NULL OR jsonb_typeof(r) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '%: receipt must be a jsonb object (got %)', label, r;
    END IF;
END $$;

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('sched-17642', 'sched-17642', 'org_sched-17642'),
    ('sched-17642b', 'sched-17642b', 'org_sched-17642b'),
    ('sched-17642c', 'sched-17642c', 'org_sched-17642c'),
    ('sched-17642e', 'sched-17642e', 'org_sched-17642e'),
    ('sched-17642f', 'sched-17642f', 'org_sched-17642f'),
    ('sched-17642g', 'sched-17642g', 'org_sched-17642g')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_sched_a', 'sched-17642', 'default', 'default', 'org_sched_a', 'active'),
    ('g_sched_custom', 'sched-17642', 'custom', 'custom', 'org_sched_custom', 'active'),
    ('g_sched_deleted', 'sched-17642', 'gone', 'custom', 'org_sched_deleted', 'deleted'),
    ('g_sched_b', 'sched-17642b', 'default', 'default', 'org_sched_b', 'active'),
    ('g_sched_c', 'sched-17642c', 'default', 'default', 'org_sched_c', 'active'),
    ('g_sched_e', 'sched-17642e', 'default', 'default', 'org_sched_e', 'active'),
    ('g_sched_f', 'sched-17642f', 'default', 'default', 'org_sched_f', 'active'),
    ('g_sched_g', 'sched-17642g', 'default', 'default', 'org_sched_g', 'active')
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
    PERFORM pg_temp.assert_receipt(r, '#17642 empty claim token');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_claim_token' THEN
        RAISE EXCEPTION '#17642: empty claim token must be refused: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        0, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 ttl=0');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'invalid_ttl_seconds' THEN
        RAISE EXCEPTION '#17642: ttl=0 must be invalid: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        300, 10, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 window=10');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'invalid_window_seconds' THEN
        RAISE EXCEPTION '#17642: window=10 must be invalid: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-a', 'not-an-outcome',
        NULL, 86400, NULL, false, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 unknown outcome');
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'invalid_outcome' THEN
        RAISE EXCEPTION '#17642: unknown outcome must be refused: %', r;
    END IF;

    -- ── 2. Graph eligibility + identity revalidation ────────────────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_missing', 'org_missing', 'worker-1', 'tok-a',
        300, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 unknown graph');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17642: unknown graph must be graph_unlisted: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_deleted', 'org_sched_deleted', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17642: deleted graph must be graph_unlisted: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_custom', 'org_sched_custom', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: demoted/custom graph must be graph_unlisted: %', r;
    END IF;
    -- Wrong org for an existing active default graph -> graph_unlisted.
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_b', 'org_sched_b', 'worker-1', 'tok-a',
        300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: wrong org must be graph_unlisted: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_WRONG', 'worker-1', 'tok-a',
        300, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 wrong namespace');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch' THEN
        RAISE EXCEPTION '#17642: wrong namespace must be identity_mismatch: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE graph_id = 'g_sched_a';
    IF n IS DISTINCT FROM 0 THEN
        RAISE EXCEPTION '#17642: a refused first claim must not seed a row (found %)', n;
    END IF;

    -- ── 3. First claim due; live lease refuses acquisition ──────────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        300, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 first claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17642: first claim must succeed: %', r;
    END IF;
    IF (r ->> 'attempt')::int IS DISTINCT FROM 1
       OR (r ->> 'coalesced_windows')::int IS DISTINCT FROM 0 THEN
        RAISE EXCEPTION '#17642: first claim must be attempt 1 with 0 coalesced: %', r;
    END IF;
    IF (r ->> 'lease_expires_at')::timestamptz IS DISTINCT FROM t0 + interval '300 seconds' THEN
        RAISE EXCEPTION '#17642: lease expiry wrong: %', r;
    END IF;

    -- Acquisition with a live lease (even the SAME token) is lease_held.
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-a',
        300, 86400, t0 + interval '60 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 same-token acquisition');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17645: acquisition must not renew a live lease: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-2', 'tok-b',
        300, 86400, t0 + interval '60 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17642: live lease must hold the second worker: %', r;
    END IF;

    -- ── 4. Expired lease reclaimable; replaced worker fenced ────────────
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-2', 'tok-b',
        300, 86400, t0 + interval '301 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 expired takeover');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '#17642: expired lease must be reclaimable as attempt 2: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-a', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '302 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 stale completion');
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'stale_claim' THEN
        RAISE EXCEPTION '#17642: replaced worker completion must be stale_claim: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17642: schedule row missing after first claim';
    END IF;
    IF rows.claim_token IS DISTINCT FROM 'tok-b' OR rows.last_outcome IS NOT NULL THEN
        RAISE EXCEPTION '#17642: stale completion must not change the row: %', row_to_json(rows);
    END IF;

    -- ── 5. Completed pass advances due; not_due before it; coalescing ───
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-b', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '302 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 completion');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'next_due_at')::timestamptz IS DISTINCT FROM
            t0 + interval '302 seconds' + interval '86400 seconds' THEN
        RAISE EXCEPTION '#17642: completion must set next due = now + window: %', r;
    END IF;
    IF (r ->> 'attempts')::int IS DISTINCT FROM 0 THEN
        RAISE EXCEPTION '#17642: completed pass must reset attempts: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17642: schedule row missing after completion';
    END IF;
    IF rows.last_outcome IS DISTINCT FROM 'completed_empty' OR rows.last_applied
       OR rows.last_completed_at IS DISTINCT FROM t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: completed_empty outcome not recorded separately: %', row_to_json(rows);
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-c',
        300, 86400, t0 + interval '3600 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_due' THEN
        RAISE EXCEPTION '#17642: claim before due must be not_due: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-d',
        300, 86400, t0 + interval '302 seconds' + interval '4 days');
    PERFORM pg_temp.assert_receipt(r, '#17642 coalesced claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'coalesced_windows')::int IS DISTINCT FROM 3 THEN
        RAISE EXCEPTION '#17642: 3 whole windows past due must coalesce into one claim: %', r;
    END IF;

    -- ── 6. Failed outcome keeps attempts; capped resets attempts ────────
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-d', 'failed',
        'graph_timeout', 86400, 900, false, t0 + interval '302 seconds' + interval '4 days');
    PERFORM pg_temp.assert_receipt(r, '#17642 failed completion');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempts')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17642: failed completion must keep attempts: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17642: schedule row missing after failed completion';
    END IF;
    IF rows.last_outcome IS DISTINCT FROM 'failed'
       OR rows.last_error_class IS DISTINCT FROM 'graph_timeout'
       OR rows.due_at IS DISTINCT FROM
            t0 + interval '302 seconds' + interval '4 days' + interval '900 seconds'
       OR rows.last_completed_at IS DISTINCT FROM t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: failed outcome/retry/due state wrong: %', row_to_json(rows);
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'worker-1', 'tok-e',
        300, 86400, t0 + interval '302 seconds' + interval '4 days' + interval '900 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 retry claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '#17642: retry claim after failure must be attempt 2: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642', 'g_sched_a', 'org_sched_a', 'tok-e', 'capped',
        NULL, 86400, NULL, false, t0 + interval '302 seconds' + interval '4 days' + interval '1000 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 capped completion');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17642: capped completion must succeed as a pass: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642' AND graph_id = 'g_sched_a';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17642: schedule row missing after capped completion';
    END IF;
    IF rows.last_outcome IS DISTINCT FROM 'capped' OR rows.attempts IS DISTINCT FROM 0
       OR rows.last_completed_at IS DISTINCT FROM t0 + interval '302 seconds' THEN
        RAISE EXCEPTION '#17642: capped outcome must not look like a completed pass: %', row_to_json(rows);
    END IF;

    -- ── 7. Completion identity mismatch clears claim; applied roundtrip ─
    r := public.claim_memory_consolidation_window(
        'sched-17642b', 'g_sched_b', 'org_sched_b', 'worker-1', 'tok-b1',
        300, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 graph B claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17642: graph B first claim must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642b', 'g_sched_b', 'org_other', 'tok-b1', 'completed_observed',
        NULL, 86400, NULL, true, t0 + interval '1 minute');
    PERFORM pg_temp.assert_receipt(r, '#17642 completion identity mismatch');
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch' THEN
        RAISE EXCEPTION '#17642: completion namespace mismatch must refuse: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642b' AND graph_id = 'g_sched_b';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17642: schedule row missing for graph B';
    END IF;
    IF rows.claim_token IS NOT NULL OR rows.lease_expires_at IS NOT NULL
       OR rows.last_outcome IS NOT NULL THEN
        RAISE EXCEPTION '#17642: identity mismatch must clear claim without recording outcome: %', row_to_json(rows);
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642b', 'g_sched_b', 'org_sched_b', 'worker-1', 'tok-b2',
        300, 86400, t0 + interval '2 minutes');
    PERFORM pg_temp.assert_receipt(r, '#17642 graph B second claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17642: graph B second claim must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642b', 'g_sched_b', 'org_sched_b', 'tok-b2', 'completed_observed',
        NULL, 86400, NULL, true, t0 + interval '3 minutes');
    PERFORM pg_temp.assert_receipt(r, '#17642 applied completion');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'applied') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17642: applied flag must round-trip on completion: %', r;
    END IF;

    -- ── 8. Renewal-only: same live token+owner+identity extends ─────────
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0);
    PERFORM pg_temp.assert_receipt(r, '#17642 graph C fixture claim');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17642: fixture claim on graph C must succeed: %', r;
    END IF;
    -- Acquisition with same token is lease_held (not a renewal).
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0 + interval '200 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17645: normal claim must not renew: %', r;
    END IF;
    -- Renewal-only with same token+owner succeeds and extends to t0+500.
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0 + interval '200 seconds', true);
    PERFORM pg_temp.assert_receipt(r, '#17642 renewal');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'renewed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'lease_expires_at')::timestamptz IS DISTINCT FROM t0 + interval '500 seconds'
       OR (r ->> 'attempt')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17642: same-token renewal must extend lease without attempt: %', r;
    END IF;
    -- Wrong owner renewal refused stale_claim; wrong token too.
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-2', 'tok-r',
        300, 86400, t0 + interval '210 seconds', true);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r -> 'renewed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'stale_claim' THEN
        RAISE EXCEPTION '#17645: wrong-owner renewal must be stale_claim: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-WRONG',
        300, 86400, t0 + interval '220 seconds', true);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'stale_claim' THEN
        RAISE EXCEPTION '#17645: wrong-token renewal must be stale_claim: %', r;
    END IF;
    -- Renewed lease still holds other workers; takeover after +501 attempt 2.
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-2', 'tok-other',
        300, 86400, t0 + interval '450 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17642: renewed lease must still hold other workers: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-2', 'tok-other',
        300, 86400, t0 + interval '501 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17642 takeover after renewal');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '#17642: takeover after renewed lease expiry must be attempt 2: %', r;
    END IF;

    -- ── 9. Expired/completed workers cannot renew or complete ───────────
    -- Graph E: claim at t0 ttl 300 expires at t0+300.
    r := public.claim_memory_consolidation_window(
        'sched-17642e', 'g_sched_e', 'org_sched_e', 'worker-A', 'tokA',
        300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: graph E claim must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642e', 'g_sched_e', 'org_sched_e', 'tokA', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '300 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17645 expired completion');
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_expired' THEN
        RAISE EXCEPTION '#17645: expired worker must not complete: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642e', 'g_sched_e', 'org_sched_e', 'worker-A', 'tokA',
        300, 86400, t0 + interval '300 seconds', true);
    PERFORM pg_temp.assert_receipt(r, '#17645 expired renewal');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_expired' THEN
        RAISE EXCEPTION '#17645: expired worker must not renew: %', r;
    END IF;

    -- Exact review reproduction on graph C: B replaces at +300, fails at +301
    -- retry 120 (due 421); A renewal at +500 must not reacquire tokA.
    r := public.complete_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'tok-other', 'failed',
        'boom', 86400, 120, false, t0 + interval '301 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fixture failed completion must succeed: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'worker-1', 'tok-r',
        300, 86400, t0 + interval '500 seconds', true);
    PERFORM pg_temp.assert_receipt(r, '#17645 delayed heartbeat');
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r -> 'renewed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'stale_claim' THEN
        RAISE EXCEPTION '#17645: delayed heartbeat must not reacquire: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642c', 'g_sched_c', 'org_sched_c', 'tok-r', 'completed_observed',
        NULL, 86400, NULL, false, t0 + interval '501 seconds');
    PERFORM pg_temp.assert_receipt(r, '#17645 stale completion after failed retry');
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'stale_claim' THEN
        RAISE EXCEPTION '#17645: stale tokA completion must be stale_claim: %', r;
    END IF;
    SELECT * INTO rows FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642c' AND graph_id = 'g_sched_c';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17645: graph C row missing';
    END IF;
    IF rows.claim_token IS NOT NULL OR rows.last_outcome IS DISTINCT FROM 'failed'
       OR rows.attempts IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION '#17645: delayed heartbeat must not mutate the row: %', row_to_json(rows);
    END IF;

    -- Same token/owner renewal on an expired existing row -> lease_expired.
    r := public.claim_memory_consolidation_window(
        'sched-17642e', 'g_sched_e', 'org_sched_e', 'worker-A', 'tokA',
        300, 86400, t0 + interval '400 seconds', true);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r -> 'renewed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_expired' THEN
        RAISE EXCEPTION '#17645: renewal on expired existing row wrong: %', r;
    END IF;
    -- Renewal on an absent row never creates one (not_claimed).
    DELETE FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642e' AND graph_id = 'g_sched_e';
    r := public.claim_memory_consolidation_window(
        'sched-17642e', 'g_sched_e', 'org_sched_e', 'worker-Z', 'tokZ',
        300, 86400, t0 + interval '400 seconds', true);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_claimed' THEN
        RAISE EXCEPTION '#17645: renewal must never create a row: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17642e' AND graph_id = 'g_sched_e';
    IF n IS DISTINCT FROM 0 THEN
        RAISE EXCEPTION '#17645: renewal-on-absent must not seed a row (found %)', n;
    END IF;

    -- ── 9b. graph.deleted_at alone / deleted org are ineligible ─────────
    UPDATE public.graphs SET deleted_at = t0 WHERE id = 'g_sched_f';
    r := public.claim_memory_consolidation_window(
        'sched-17642f', 'g_sched_f', 'org_sched_f', 'w', 't', 300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: graph.deleted_at alone claim must be graph_unlisted: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642f', 'g_sched_f', 'org_sched_f', 't', 'completed_empty',
        NULL, 86400, NULL, false, t0);
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: graph.deleted_at alone complete must be graph_unlisted: %', r;
    END IF;
    UPDATE public.organizations SET deleted_at = t0 WHERE id = 'sched-17642g';
    r := public.claim_memory_consolidation_window(
        'sched-17642g', 'g_sched_g', 'org_sched_g', 'w', 't', 300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: deleted org claim must be graph_unlisted: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17642g', 'g_sched_g', 'org_sched_g', 't', 'completed_empty',
        NULL, 86400, NULL, false, t0);
    IF (r -> 'completed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: deleted org complete must be graph_unlisted: %', r;
    END IF;
    -- Restoring both eligibility fields makes the graph claimable again.
    UPDATE public.graphs SET deleted_at = NULL WHERE id = 'g_sched_f';
    UPDATE public.organizations SET deleted_at = NULL WHERE id = 'sched-17642g';
    r := public.claim_memory_consolidation_window(
        'sched-17642f', 'g_sched_f', 'org_sched_f', 'w', 't', 300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: restored graph claim must succeed: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'sched-17642g', 'g_sched_g', 'org_sched_g', 'w', 't', 300, 86400, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: restored org claim must succeed: %', r;
    END IF;

    -- ── 10. Grants: service_role only; RLS enabled ─────────────────────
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
    IF NOT EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname = 'claim_memory_consolidation_window'
           AND pg_get_function_identity_arguments(p.oid) =
               'p_org_id text, p_graph_id text, p_graph_namespace text, '
               'p_worker_id text, p_claim_token text, p_ttl_seconds integer, '
               'p_window_seconds integer, p_now timestamp with time zone, '
               'p_renew_only boolean'
           AND has_function_privilege('service_role', p.oid, 'EXECUTE')
    ) THEN
        RAISE EXCEPTION '#17645: claim RPC grant signature must include p_renew_only boolean';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_schedule WHERE org_id IN
    ('sched-17642', 'sched-17642b', 'sched-17642c', 'sched-17642e',
     'sched-17642f', 'sched-17642g');
DELETE FROM public.memory_consolidation_eligibility WHERE org_id IN
    ('sched-17642', 'sched-17642b', 'sched-17642c', 'sched-17642e',
     'sched-17642f', 'sched-17642g');
DELETE FROM public.graphs WHERE org_id IN
    ('sched-17642', 'sched-17642b', 'sched-17642c', 'sched-17642e',
     'sched-17642f', 'sched-17642g');
DELETE FROM public.organizations WHERE id IN
    ('sched-17642', 'sched-17642b', 'sched-17642c', 'sched-17642e',
     'sched-17642f', 'sched-17642g');
