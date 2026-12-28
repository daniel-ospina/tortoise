-- Assertion suite for migration 20261229020000 (#17643, #17645): durable
-- fair-progress cursor for the memory-consolidation sweep.
--
-- Runs against the REAL SQL function on PGlite. Every check RAISEs on failure.
-- Assertions use IS DISTINCT FROM, explicit JSON boolean/key checks and FOUND
-- checks so an empty/partial receipt ({}) or a missing row can never bypass an
-- IF (a NULL comparison is NULL, not TRUE). Covers:
--   1. argument validation (missing key, half-specified expected cursor);
--   2. absent row with a NON-NULL expected cursor -> cursor_moved (absent),
--      and no row is created;
--   3. first advance inserts the singleton row (expected NULL/NULL);
--   4. compare-and-set advance with the expected cursor moves it;
--   5. stale expected cursor is refused as cursor_moved and changes nothing;
--   6. unchanged advance reports unchanged;
--   7. service_role-only grants + RLS enabled.

DO $$
DECLARE
    t0 timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    r  jsonb;
    row public.memory_consolidation_sweep_cursor%ROWTYPE;
    n  bigint;
BEGIN
    -- ── 1. Argument validation ───────────────────────────────────────────
    r := public.advance_memory_consolidation_sweep_cursor(
        '', 'g1', NULL, NULL, t0);
    IF r IS NULL OR jsonb_typeof(r) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '#17643: receipt must be a jsonb object: %', r;
    END IF;
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_cursor_key' THEN
        RAISE EXCEPTION '#17643: empty cursor key must be refused: %', r;
    END IF;
    r := public.advance_memory_consolidation_sweep_cursor(
        'o1', 'g1', 'o1', NULL, t0);
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'invalid_expected_cursor' THEN
        RAISE EXCEPTION '#17643: half expected cursor must be refused: %', r;
    END IF;

    -- ── 2. Absent row + non-null expected -> cursor_moved, no insert ────
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-a', 'g_a', 'org-old', 'g_old', t0);
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'cursor_moved'
       OR (r -> 'after_org_id') IS DISTINCT FROM 'null'::jsonb
       OR (r -> 'after_graph_id') IS DISTINCT FROM 'null'::jsonb THEN
        RAISE EXCEPTION '#17643: absent row with expected cursor must be cursor_moved: %', r;
    END IF;
    SELECT count(*) INTO n FROM public.memory_consolidation_sweep_cursor;
    IF n <> 0 THEN
        RAISE EXCEPTION '#17643: refused expected-cursor advance must not create a row (found %)', n;
    END IF;

    -- ── 3. First advance inserts the singleton ──────────────────────────
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-a', 'g_a', NULL, NULL, t0);
    IF (r -> 'advanced') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'after_org_id') IS DISTINCT FROM 'org-a'
       OR (r ->> 'after_graph_id') IS DISTINCT FROM 'g_a' THEN
        RAISE EXCEPTION '#17643: first cursor advance wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_sweep_cursor WHERE id = 'global';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17643: cursor row missing after first advance';
    END IF;
    IF row.after_org_id IS DISTINCT FROM 'org-a'
       OR row.after_graph_id IS DISTINCT FROM 'g_a' THEN
        RAISE EXCEPTION '#17643: cursor row not stored: %', row_to_json(row);
    END IF;

    -- ── 4. Compare-and-set advance with the expected cursor ─────────────
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-b', 'g_b', 'org-a', 'g_a', t0 + interval '5 minutes');
    IF (r -> 'advanced') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'after_org_id') IS DISTINCT FROM 'org-b'
       OR (r ->> 'after_graph_id') IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: CAS advance with expected cursor must succeed: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_sweep_cursor WHERE id = 'global';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17643: cursor row missing after CAS advance';
    END IF;
    IF row.after_org_id IS DISTINCT FROM 'org-b'
       OR row.after_graph_id IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: cursor not advanced: %', row_to_json(row);
    END IF;

    -- ── 5. Stale expected cursor is refused, nothing changes ────────────
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-c', 'g_c', 'org-a', 'g_a', t0 + interval '10 minutes');
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'cursor_moved'
       OR (r ->> 'after_org_id') IS DISTINCT FROM 'org-b'
       OR (r ->> 'after_graph_id') IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: stale expected cursor must be cursor_moved: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_sweep_cursor WHERE id = 'global';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17643: cursor row missing after stale advance';
    END IF;
    IF row.after_org_id IS DISTINCT FROM 'org-b'
       OR row.after_graph_id IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: refused advance must not change cursor: %', row_to_json(row);
    END IF;

    -- ── 5b. Differing in EACH key singly is cursor_moved (not just both) ─
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-c', 'g_c', 'org-a', 'g_b', t0 + interval '11 minutes');
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'cursor_moved'
       OR (r ->> 'after_org_id') IS DISTINCT FROM 'org-b'
       OR (r ->> 'after_graph_id') IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: org-only cursor difference must be cursor_moved: %', r;
    END IF;
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-c', 'g_c', 'org-b', 'g_a', t0 + interval '12 minutes');
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'cursor_moved'
       OR (r ->> 'after_org_id') IS DISTINCT FROM 'org-b'
       OR (r ->> 'after_graph_id') IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: graph-only cursor difference must be cursor_moved: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_sweep_cursor WHERE id = 'global';
    IF NOT FOUND OR row.after_org_id IS DISTINCT FROM 'org-b'
       OR row.after_graph_id IS DISTINCT FROM 'g_b' THEN
        RAISE EXCEPTION '#17643: single-key stale CAS must not change cursor: %',
            row_to_json(row);
    END IF;

    -- ── 6. Unchanged advance is a no-op ─────────────────────────────────
    r := public.advance_memory_consolidation_sweep_cursor(
        'org-b', 'g_b', 'org-b', 'g_b', t0 + interval '15 minutes');
    IF (r -> 'advanced') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'unchanged' THEN
        RAISE EXCEPTION '#17643: unchanged cursor must be unchanged: %', r;
    END IF;

    -- ── 7. Grants: service_role only + RLS ──────────────────────────────
    IF NOT (SELECT relrowsecurity FROM pg_class
             WHERE oid = 'public.memory_consolidation_sweep_cursor'::regclass) THEN
        RAISE EXCEPTION '#17643: RLS must be enabled on sweep cursor table';
    END IF;
    IF has_table_privilege('anon', 'public.memory_consolidation_sweep_cursor', 'SELECT')
       OR has_table_privilege('authenticated', 'public.memory_consolidation_sweep_cursor', 'SELECT')
       OR NOT has_table_privilege('service_role', 'public.memory_consolidation_sweep_cursor', 'SELECT') THEN
        RAISE EXCEPTION '#17643: cursor table grants must be service_role only';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace
         WHERE ns.nspname = 'public'
           AND p.proname = 'advance_memory_consolidation_sweep_cursor'
           AND (has_function_privilege('anon', p.oid, 'EXECUTE')
                OR has_function_privilege('authenticated', p.oid, 'EXECUTE')
                OR NOT has_function_privilege('service_role', p.oid, 'EXECUTE'))
    ) THEN
        RAISE EXCEPTION '#17643: cursor RPC grants must be service_role only';
    END IF;
END $$;

DELETE FROM public.memory_consolidation_sweep_cursor WHERE id = 'global';
