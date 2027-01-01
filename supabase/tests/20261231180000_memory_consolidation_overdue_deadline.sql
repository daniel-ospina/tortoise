-- Assertion suite for migration 20261231180000 (#17957): independent daily
-- observation deadline, retry-clock independence, and overdue flag parity.
--
-- Covers:
--   1. claim first sight sets observation_due_at = now; successful completion
--      advances it to now + window; failed/unavailable/capped never move it;
--   2. repeated unavailable failures advance due_at (retry backoff) while the
--      missed deadline stays fixed; flag at one full window past the missed
--      deadline fires even when a failed outcome is inside the trailing window;
--   3. not_yet_overdue before the exact boundary (equality is overdue) and
--      already_flagged dedup inside one window; next_retry_at is actual retry;
--   4. capped outcome never clears the gap / never moves the deadline;
--   5. successful recovery advances the deadline and clears the overdue state;
--   6. active lease still refuses (lease_held), expired lease flags;
--   7. legacy/direct rows without observation_due_at fall back to
--      last_completed_at + window, then due_at;
--   8. grants stay service_role only.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('sched-17957', 'sched-17957', 'org_sched-17957'),
    ('sched-17957-cap', 'sched-17957-cap', 'org_sched-17957-cap'),
    ('sched-17957-lease', 'sched-17957-lease', 'org_sched-17957-lease'),
    ('sched-17957-legacy', 'sched-17957-legacy', 'org_sched-17957-legacy')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_17957', 'sched-17957', 'default', 'default', 'org_g_17957', 'active'),
    ('g_17957_cap', 'sched-17957-cap', 'default', 'default', 'org_g_17957_cap', 'active'),
    ('g_17957_lease', 'sched-17957-lease', 'default', 'default', 'org_g_17957_lease', 'active'),
    ('g_17957_legacy', 'sched-17957-legacy', 'default', 'default', 'org_g_17957_legacy', 'active')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0 timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    w  INTEGER := 86400;
    r  jsonb;
    row public.memory_consolidation_schedule%ROWTYPE;
    v_deadline timestamptz;
BEGIN
    -- ── 1. Claim + successful completion set the daily deadline ────────
    r := public.claim_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'w1', 'tok-1',
        300, w, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: first claim must succeed: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957' AND graph_id = 'g_17957';
    IF NOT FOUND OR row.observation_due_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17957: first sight observation_due_at must equal t0: %',
            row_to_json(row);
    END IF;

    r := public.complete_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'tok-1',
        'completed_empty', NULL, w, NULL, false, t0 + interval '10 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: fixture completion must succeed: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957' AND graph_id = 'g_17957';
    v_deadline := t0 + interval '10 seconds' + make_interval(secs => w);
    IF row.observation_due_at IS DISTINCT FROM v_deadline
       OR row.due_at IS DISTINCT FROM v_deadline THEN
        RAISE EXCEPTION '#17957: successful completion must advance both clocks: %',
            row_to_json(row);
    END IF;

    -- ── 2. Failure moves retry due_at, never observation_due_at ───────
    r := public.claim_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'w2', 'tok-2',
        300, w, v_deadline);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: second claim must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'tok-2',
        'unavailable', 'observation_timeout', w, 60, false,
        v_deadline + interval '10 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: failure completion must succeed: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957' AND graph_id = 'g_17957';
    IF row.observation_due_at IS DISTINCT FROM v_deadline THEN
        RAISE EXCEPTION '#17957: failure must not move observation_due_at: %',
            row_to_json(row);
    END IF;
    IF row.due_at IS DISTINCT FROM v_deadline + interval '70 seconds' THEN
        RAISE EXCEPTION '#17957: failure must advance retry due_at by retry_seconds: %',
            row_to_json(row);
    END IF;

    -- Just before the full window past the missed deadline: not yet overdue.
    r := public.flag_memory_consolidation_overdue(
        'sched-17957', 'g_17957', 'org_g_17957', 'operator:test', w,
        v_deadline + make_interval(secs => w) - interval '1 second');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_yet_overdue'
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM v_deadline
       OR (r ->> 'overdue_after')::timestamptz IS DISTINCT FROM
            v_deadline + make_interval(secs => w)
       OR (r ->> 'due_at')::timestamptz IS DISTINCT FROM
            v_deadline + interval '70 seconds' THEN
        RAISE EXCEPTION '#17957: pre-boundary refusal wrong: %', r;
    END IF;

    -- Exact boundary: equality is overdue, even though the failed outcome is
    -- inside the trailing window (a failure is not coverage), and
    -- next_retry_at is the actual retry (now, because due_at is past).
    r := public.flag_memory_consolidation_overdue(
        'sched-17957', 'g_17957', 'org_g_17957', 'operator:test', w,
        v_deadline + make_interval(secs => w));
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'overdue') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'overdue_count') IS DISTINCT FROM '1'
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM v_deadline
       OR (r ->> 'overdue_after')::timestamptz IS DISTINCT FROM
            v_deadline + make_interval(secs => w)
       OR (r ->> 'next_retry_at')::timestamptz IS DISTINCT FROM
            v_deadline + make_interval(secs => w) THEN
        RAISE EXCEPTION '#17957: exact-boundary flag wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957' AND graph_id = 'g_17957';
    IF row.overdue_owner IS DISTINCT FROM 'operator:test'
       OR row.overdue_count IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17957: durable overdue state wrong: %', row_to_json(row);
    END IF;

    -- Same-window repeat is deduped.
    r := public.flag_memory_consolidation_overdue(
        'sched-17957', 'g_17957', 'org_g_17957', 'operator:test', w,
        v_deadline + make_interval(secs => w) + interval '1 hour');
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'already_flagged'
       OR (r ->> 'overdue_count') IS DISTINCT FROM '1' THEN
        RAISE EXCEPTION '#17957: same-window repeat must be already_flagged: %', r;
    END IF;

    -- ── 3. Capped outcome never advances the missed deadline ──────────
    r := public.claim_memory_consolidation_window(
        'sched-17957-cap', 'g_17957_cap', 'org_g_17957_cap', 'w1', 'cap-1',
        300, w, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: cap fixture claim failed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17957-cap', 'g_17957_cap', 'org_g_17957_cap', 'cap-1',
        'capped', NULL, w, NULL, false, t0 + interval '10 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: cap completion failed: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957-cap' AND graph_id = 'g_17957_cap';
    IF row.observation_due_at IS DISTINCT FROM t0
       OR row.last_completed_at IS NOT NULL THEN
        RAISE EXCEPTION '#17957: capped must not advance deadline/completed: %',
            row_to_json(row);
    END IF;
    -- Second capped pass also preserves the original missed deadline.
    r := public.claim_memory_consolidation_window(
        'sched-17957-cap', 'g_17957_cap', 'org_g_17957_cap', 'w2', 'cap-2',
        300, w, t0 + interval '10 seconds' + make_interval(secs => w));
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: second cap claim failed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17957-cap', 'g_17957_cap', 'org_g_17957_cap', 'cap-2',
        'capped', NULL, w, NULL, false,
        t0 + interval '20 seconds' + make_interval(secs => w));
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957-cap' AND graph_id = 'g_17957_cap';
    IF row.observation_due_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17957: repeated capped moved observation_due_at: %',
            row_to_json(row);
    END IF;
    -- At t0+W (exact threshold) the capped graph is overdue despite the
    -- recent capped outcome inside the trailing window.
    r := public.flag_memory_consolidation_overdue(
        'sched-17957-cap', 'g_17957_cap', 'org_g_17957_cap',
        'operator:test', w, t0 + make_interval(secs => w));
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM t0
       OR (r ->> 'overdue_after')::timestamptz IS DISTINCT FROM
            t0 + make_interval(secs => w) THEN
        RAISE EXCEPTION '#17957: capped graph must be overdue at exact threshold: %', r;
    END IF;

    -- ── 4. Successful recovery advances the deadline / clears the gap ─
    -- Continue sched-17957 after its failure: catch up successfully.
    r := public.claim_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'w3', 'tok-3',
        300, w, v_deadline + make_interval(secs => w) + interval '30 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: recovery claim failed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'sched-17957', 'g_17957', 'org_g_17957', 'tok-3',
        'completed_observed', NULL, w, NULL, false,
        v_deadline + make_interval(secs => w) + interval '30 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: recovery completion failed: %', r;
    END IF;
    v_deadline := v_deadline + make_interval(secs => w)
                 + interval '30 seconds' + make_interval(secs => w);
    SELECT * INTO row FROM public.memory_consolidation_schedule
     WHERE org_id = 'sched-17957' AND graph_id = 'g_17957';
    IF row.observation_due_at IS DISTINCT FROM v_deadline
       OR row.last_completed_at IS DISTINCT FROM
            v_deadline - make_interval(secs => w) THEN
        RAISE EXCEPTION '#17957: recovery must advance deadline/completed: %',
            row_to_json(row);
    END IF;
    -- Again one full window past the NEW deadline (a new window index).
    r := public.flag_memory_consolidation_overdue(
        'sched-17957', 'g_17957', 'org_g_17957', 'operator:test', w,
        v_deadline + make_interval(secs => w));
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'overdue_count') IS DISTINCT FROM '2' THEN
        RAISE EXCEPTION '#17957: next missed deadline after recovery wrong: %', r;
    END IF;

    -- ── 5. Lease blocks; expiry at boundary flags ─────────────────────
    r := public.claim_memory_consolidation_window(
        'sched-17957-lease', 'g_17957_lease', 'org_g_17957_lease',
        'w1', 'lease-1', 300, w, t0);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: lease fixture claim failed: %', r;
    END IF;
    -- Take a fresh lease crossing the t0+W threshold (expires t0+W+300).
    r := public.claim_memory_consolidation_window(
        'sched-17957-lease', 'g_17957_lease', 'org_g_17957_lease',
        'w2', 'lease-2', 600, w, t0 + make_interval(secs => w) - interval '300 seconds');
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: lease crossing claim failed: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17957-lease', 'g_17957_lease', 'org_g_17957_lease',
        'operator:test', w, t0 + make_interval(secs => w));
    IF (r -> 'flagged') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'lease_held' THEN
        RAISE EXCEPTION '#17957: live lease must block overdue: %', r;
    END IF;
    r := public.flag_memory_consolidation_overdue(
        'sched-17957-lease', 'g_17957_lease', 'org_g_17957_lease',
        'operator:test', w, t0 + make_interval(secs => w) + interval '300 seconds');
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM t0
       OR (r ->> 'overdue_after')::timestamptz IS DISTINCT FROM
            t0 + make_interval(secs => w) THEN
        RAISE EXCEPTION '#17957: expired lease at boundary must flag: %', r;
    END IF;

    -- ── 6. Legacy/direct rows fall back to last_completed_at, then due_at ─
    INSERT INTO public.memory_consolidation_schedule
        (org_id, graph_id, graph_namespace, due_at, window_seconds,
         last_completed_at)
    VALUES
        ('sched-17957-legacy', 'g_17957_legacy', 'org_g_17957_legacy',
         t0 + make_interval(secs => 2 * w), w, t0)
    ON CONFLICT (org_id, graph_id) DO UPDATE
        SET observation_due_at = NULL,
            due_at = EXCLUDED.due_at,
            window_seconds = EXCLUDED.window_seconds,
            last_completed_at = EXCLUDED.last_completed_at,
            overdue_flagged_at = NULL,
            overdue_owner = NULL,
            overdue_count = 0,
            last_outcome = NULL,
            last_outcome_at = NULL,
            lease_expires_at = NULL,
            claim_token = NULL,
            claimed_by = NULL;
    r := public.flag_memory_consolidation_overdue(
        'sched-17957-legacy', 'g_17957_legacy', 'org_g_17957_legacy',
        'operator:test', w, t0 + make_interval(secs => 2 * w));
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM
            t0 + make_interval(secs => w) THEN
        RAISE EXCEPTION '#17957: legacy fallback must use last_completed_at + window: %', r;
    END IF;

    -- Never-completed legacy row with an eligibility anchor: fallback to the
    -- anchor (not the retry due_at, which sits in the future).
    r := public.anchor_memory_consolidation_eligibility(
        'sched-17957-legacy', 'g_17957_legacy', 'org_g_17957_legacy', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17957: legacy anchor fixture failed: %', r;
    END IF;
    UPDATE public.memory_consolidation_schedule
       SET observation_due_at = NULL,
           last_completed_at = NULL,
           due_at = t0 + make_interval(secs => 2 * w),
           overdue_flagged_at = NULL,
           overdue_owner = NULL,
           overdue_count = 0,
           last_outcome = NULL,
           last_outcome_at = NULL
     WHERE org_id = 'sched-17957-legacy' AND graph_id = 'g_17957_legacy';
    r := public.flag_memory_consolidation_overdue(
        'sched-17957-legacy', 'g_17957_legacy', 'org_g_17957_legacy',
        'operator:test', w, t0 + make_interval(secs => w));
    IF (r -> 'flagged') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'observation_due_at')::timestamptz IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17957: legacy never-completed fallback must use eligibility anchor: %', r;
    END IF;

    -- ── 7. Grants stay service_role only ──────────────────────────────
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname IN ('claim_memory_consolidation_window',
                             'complete_memory_consolidation_window',
                             'flag_memory_consolidation_overdue')
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
                OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17957: scheduler RPC grants must be service_role only';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_schedule WHERE org_id IN (
    'sched-17957', 'sched-17957-cap', 'sched-17957-lease', 'sched-17957-legacy');
DELETE FROM public.memory_consolidation_eligibility WHERE org_id IN (
    'sched-17957', 'sched-17957-cap', 'sched-17957-lease', 'sched-17957-legacy');
DELETE FROM public.graphs WHERE org_id IN (
    'sched-17957', 'sched-17957-cap', 'sched-17957-lease', 'sched-17957-legacy');
DELETE FROM public.organizations WHERE id IN (
    'sched-17957', 'sched-17957-cap', 'sched-17957-lease', 'sched-17957-legacy');
