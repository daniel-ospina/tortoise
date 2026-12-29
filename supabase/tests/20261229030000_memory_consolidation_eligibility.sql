-- Assertion suite for migration 20261229030000 (#17644, #17645): durable
-- eligibility anchor + eligibility-period transition trigger.
--
-- NULL-safe assertions: IS DISTINCT FROM, JSON booleans compared via -> (not
-- ->>), required-field checks and FOUND after SELECTs. Covers:
--   1. argument validation (org/graph/namespace);
--   2. anchor validates the ACTUAL active nondeleted default (org, graph,
--      namespace): wrong org, wrong namespace, deleted graph, demoted/custom
--      graph are refused WITHOUT creating or overwriting a row;
--   3. first anchor inserts and reports created=true / anchored=true;
--   4. repeat anchor preserves first_seen_at (created=false), even with a
--      later p_now — restarts/concurrent first sightings do not move the clock;
--   5. promotion A -> B -> A between polls discards the old eligibility and
--      schedule state (lease, completed outcome, due_at) transactionally: the
--      re-promoted graph gets a FRESH first_seen_at, fresh due deadline and no
--      old lease/completed status; valid subsequent anchor/claim work;
--   6. grants: service_role only + RLS enabled + trigger installed.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('elig-17644', 'elig-17644', 'org_elig-17644_ga'),
    ('elig-other', 'elig-other', 'org_elig-other_x')
ON CONFLICT (id) DO NOTHING;
INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_elig_old', 'elig-17644', 'a', 'default', 'org_elig-17644_ga', 'active'),
    ('g_elig_promoted', 'elig-17644', 'b', 'custom', 'org_elig-17644_gb', 'active'),
    ('g_elig_deleted', 'elig-17644', 'gone', 'custom', 'org_elig-17644_gone', 'deleted'),
    ('g_other_default', 'elig-other', 'default', 'default', 'org_elig-other_x', 'active')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0       timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    t_fresh  timestamptz := '2027-01-03T00:00:00+00'::timestamptz;
    r        jsonb;
    row      public.memory_consolidation_eligibility%ROWTYPE;
    srow     public.memory_consolidation_schedule%ROWTYPE;
    n        bigint;
BEGIN
    -- ── 1. Argument validation ───────────────────────────────────────────
    r := public.anchor_memory_consolidation_eligibility('', 'g_elig_old', 'org_elig-17644_ga', t0);
    IF r IS NULL OR jsonb_typeof(r) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '#17644: receipt must be a jsonb object: %', r;
    END IF;
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_org_id' THEN
        RAISE EXCEPTION '#17644: missing org must be refused: %', r;
    END IF;
    r := public.anchor_memory_consolidation_eligibility('elig-17644', '', 'org_elig-17644_ga', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_graph_id' THEN
        RAISE EXCEPTION '#17644: missing graph must be refused: %', r;
    END IF;
    r := public.anchor_memory_consolidation_eligibility('elig-17644', 'g_elig_old', '', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_graph_namespace' THEN
        RAISE EXCEPTION '#17644: missing namespace must be refused: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility;
    IF n <> 0 THEN
        RAISE EXCEPTION '#17644: refused anchors must not create rows (found %)', n;
    END IF;

    -- ── 2. Anchor validates the ACTUAL active default, never inserts junk ─
    -- Wrong org, correct namespace: graph belongs to elig-17644, not elig-other.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-other', 'g_elig_old', 'org_elig-17644_ga', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: wrong org must be not_eligible: %', r;
    END IF;
    -- Correct org, wrong namespace: must not seed row under wrong key or
    -- overwrite a correct later anchor.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_WRONG', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch'
       OR (r ->> 'listed_graph_namespace') IS DISTINCT FROM 'org_elig-17644_ga' THEN
        RAISE EXCEPTION '#17645: wrong namespace must be identity_mismatch: %', r;
    END IF;
    -- Deleted graph refused.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_deleted', 'org_elig-17644_gone', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: deleted graph must be not_eligible: %', r;
    END IF;
    -- Demoted/custom graph refused.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_promoted', 'org_elig-17644_gb', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: custom graph must be not_eligible: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility;
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: refused anchors must not insert rows (found %)', n;
    END IF;

    -- ── 3. First anchor inserts; repeat keeps first_seen_at ─────────────
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t0
       OR (r ->> 'graph_namespace') IS DISTINCT FROM 'org_elig-17644_ga' THEN
        RAISE EXCEPTION '#17644: first anchor wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17644: eligibility row missing after anchor';
    END IF;
    IF row.graph_namespace IS DISTINCT FROM 'org_elig-17644_ga'
       OR row.first_seen_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: stored eligibility wrong: %', row_to_json(row);
    END IF;
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga',
        t0 + interval '4 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: repeat anchor must preserve first_seen_at: %', r;
    END IF;
    -- Namespace mismatch on an anchored graph refuses without overwriting.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_WRONG', t0 + interval '5 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch' THEN
        RAISE EXCEPTION '#17645: anchored graph namespace mismatch must refuse: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF NOT FOUND OR row.graph_namespace IS DISTINCT FROM 'org_elig-17644_ga'
       OR row.first_seen_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: refused anchor must not overwrite: %', row_to_json(row);
    END IF;

    -- ── 4. Old period state: complete a claim on A, anchor, then promote A -> B -> A
    -- Claim + complete on A creates a schedule row with completion status and
    -- due in the future; this is the stale state that must NOT survive.
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'worker-old', 'tok-old',
        300, 86400, t0, false);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fixture claim on A must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'tok-old', 'completed_empty',
        NULL, 86400, NULL, false, t0 + interval '60 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fixture completion on A must succeed: %', r;
    END IF;
    SELECT * INTO srow FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF NOT FOUND OR srow.last_outcome IS DISTINCT FROM 'completed_empty' THEN
        RAISE EXCEPTION '#17645: fixture schedule row on A missing/wrong: %', row_to_json(srow);
    END IF;

    -- Promotion transaction 1: A default -> B default. A's trigger (old
    -- eligible -> false) DISCARDS A's eligibility + schedule rows.
    r := public.promote_default_graph('elig-17644', 'g_elig_promoted');
    IF (r ->> 'ok') IS DISTINCT FROM 'true' THEN
        RAISE EXCEPTION '#17645: promote A->B failed: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: A eligibility anchor survived demotion (found %)', n;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: A schedule row survived demotion (found %)', n;
    END IF;

    -- While A is demoted: anchor and claim are refused as not eligible.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', t0 + interval '1 day');
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: demoted A anchor must be not_eligible: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'worker-z', 'tok-z',
        300, 86400, t0 + interval '1 day', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: demoted A claim must be graph_unlisted: %', r;
    END IF;

    -- B gets its own eligibility period and completed state while default.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_promoted', 'org_elig-17644_gb', t0 + interval '1 day');
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: B fresh anchor must succeed: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_promoted', 'org_elig-17644_gb', 'worker-b', 'tok-b',
        300, 86400, t0 + interval '1 day', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fixture claim on B must succeed: %', r;
    END IF;
    r := public.complete_memory_consolidation_window(
        'elig-17644', 'g_elig_promoted', 'org_elig-17644_gb', 'tok-b', 'completed_observed',
        NULL, 86400, NULL, true, t0 + interval '1 day' + interval '60 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fixture completion on B must succeed: %', r;
    END IF;

    -- Promotion transaction 2: B default -> A default — A -> B -> A happened
    -- entirely between two sweep polls. B's trigger discards B's state too.
    r := public.promote_default_graph('elig-17644', 'g_elig_old');
    IF (r ->> 'ok') IS DISTINCT FROM 'true' THEN
        RAISE EXCEPTION '#17645: promote B->A failed: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id IN ('g_elig_old', 'g_elig_promoted');
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: eligibility rows survived A->B->A (found %)', n;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id IN ('g_elig_old', 'g_elig_promoted');
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: schedule rows survived A->B->A (found %)', n;
    END IF;

    -- Fresh period on re-promoted A: first_seen_at is t_fresh (not t0), and
    -- the schedule row starts clean: attempt 1, no old lease/outcome, due
    -- immediately on claim (not inheriting the old +window deadline).
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', t_fresh);
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t_fresh THEN
        RAISE EXCEPTION '#17645: re-promoted A must anchor a fresh period: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF NOT FOUND OR row.first_seen_at IS DISTINCT FROM t_fresh THEN
        RAISE EXCEPTION '#17645: re-promoted A anchor is stale: %', row_to_json(row);
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'worker-new', 'tok-new',
        300, 86400, t_fresh, false);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 1
       OR (r ->> 'lease_expires_at')::timestamptz IS DISTINCT FROM t_fresh + interval '300 seconds' THEN
        RAISE EXCEPTION '#17645: fresh period claim must be clean attempt 1: %', r;
    END IF;
    SELECT * INTO srow FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17645: fresh schedule row missing';
    END IF;
    IF srow.due_at IS DISTINCT FROM t_fresh
       OR srow.last_outcome IS NOT NULL
       OR srow.last_completed_at IS NOT NULL
       OR srow.last_applied
       OR srow.attempts IS DISTINCT FROM 1
       OR srow.claim_token IS DISTINCT FROM 'tok-new' THEN
        RAISE EXCEPTION '#17645: re-promoted A schedule inherited stale state: %', row_to_json(srow);
    END IF;
    r := public.complete_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'tok-new', 'completed_empty',
        NULL, 86400, NULL, false, t_fresh + interval '60 seconds');
    IF (r -> 'completed') IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION '#17645: fresh period completion must succeed: %', r;
    END IF;

    -- ── 4b. Namespace change ALONE ends the eligibility period ──────────
    UPDATE public.graphs SET namespace = 'org_elig-17644_ga2'
     WHERE id = 'g_elig_old';
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: eligibility anchor survived namespace-only change (found %)', n;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: schedule row survived namespace-only change (found %)', n;
    END IF;
    UPDATE public.graphs SET namespace = 'org_elig-17644_ga'
     WHERE id = 'g_elig_old';

    -- ── 4c. graph.deleted_at alone is ineligible and trigger-resets ─────
    UPDATE public.graphs SET deleted_at = t_fresh + interval '2 days'
     WHERE id = 'g_elig_old';
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: eligibility anchor survived deleted_at-only change (found %)', n;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_old';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: schedule row survived deleted_at-only change (found %)', n;
    END IF;
    -- Status is still active, so only a deleted_at IS NULL check refuses these.
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga',
        t_fresh + interval '2 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: graph.deleted_at alone anchor must be not_eligible: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'w-del', 'tok-del',
        300, 86400, t_fresh + interval '2 days', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: graph.deleted_at alone claim must be graph_unlisted: %', r;
    END IF;
    -- Restoring deleted_at makes it eligible again with a fresh period.
    UPDATE public.graphs SET deleted_at = NULL WHERE id = 'g_elig_old';
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga',
        t_fresh + interval '3 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t_fresh + interval '3 days' THEN
        RAISE EXCEPTION '#17645: restored graph must anchor fresh: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'w-rest', 'tok-rest',
        300, 86400, t_fresh + interval '3 days', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17645: restored graph fresh claim wrong: %', r;
    END IF;

    -- ── 4d. Org soft-delete ends periods, refuses, then restore is fresh ─
    UPDATE public.organizations SET deleted_at = t_fresh + interval '4 days'
     WHERE id = 'elig-17644';
    SELECT count(*) INTO n FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: eligibility rows survived org soft-delete (found %)', n;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_schedule
     WHERE org_id = 'elig-17644';
    IF n <> 0 THEN
        RAISE EXCEPTION '#17645: schedule rows survived org soft-delete (found %)', n;
    END IF;
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga',
        t_fresh + interval '4 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'not_eligible' THEN
        RAISE EXCEPTION '#17645: deleted org anchor must be not_eligible: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'w-org', 'tok-org',
        300, 86400, t_fresh + interval '4 days', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'graph_unlisted' THEN
        RAISE EXCEPTION '#17645: deleted org claim must be graph_unlisted: %', r;
    END IF;
    UPDATE public.organizations SET deleted_at = NULL WHERE id = 'elig-17644';
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga',
        t_fresh + interval '5 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t_fresh + interval '5 days' THEN
        RAISE EXCEPTION '#17645: restored org must anchor fresh: %', r;
    END IF;
    r := public.claim_memory_consolidation_window(
        'elig-17644', 'g_elig_old', 'org_elig-17644_ga', 'w-org2', 'tok-org2',
        300, 86400, t_fresh + interval '5 days', false);
    IF (r -> 'claimed') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'attempt')::int IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION '#17645: restored org fresh claim wrong: %', r;
    END IF;

    -- ── 5. Grants / RLS / trigger installed ────────────────────────────
    IF NOT (SELECT relrowsecurity FROM pg_class
             WHERE oid = 'public.memory_consolidation_eligibility'::regclass) THEN
        RAISE EXCEPTION '#17644: RLS must be enabled on eligibility table';
    END IF;
    IF has_table_privilege('anon', 'public.memory_consolidation_eligibility', 'SELECT')
       OR has_table_privilege('authenticated', 'public.memory_consolidation_eligibility', 'SELECT')
       OR NOT has_table_privilege('service_role', 'public.memory_consolidation_eligibility', 'SELECT') THEN
        RAISE EXCEPTION '#17644: eligibility table grants must be service_role only';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname = 'anchor_memory_consolidation_eligibility'
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
                OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17644: anchor RPC grants must be service_role only';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger t
         WHERE t.tgname = 'trg_memory_consolidation_graph_eligibility_transition'
           AND t.tgrelid = 'public.graphs'::regclass
    ) THEN
        RAISE EXCEPTION '#17645: eligibility transition trigger missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger t
         WHERE t.tgname = 'trg_memory_consolidation_org_eligibility_transition'
           AND t.tgrelid = 'public.organizations'::regclass
    ) THEN
        RAISE EXCEPTION '#17645: organization eligibility transition trigger missing';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname IN ('memory_consolidation_graph_eligibility_transition',
                             'memory_consolidation_org_eligibility_transition')
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17645: trigger functions must not be public executable';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_schedule WHERE org_id IN ('elig-17644', 'elig-other');
DELETE FROM public.memory_consolidation_eligibility WHERE org_id IN ('elig-17644', 'elig-other');
DELETE FROM public.graphs WHERE org_id IN ('elig-17644', 'elig-other');
DELETE FROM public.organizations WHERE id IN ('elig-17644', 'elig-other');
