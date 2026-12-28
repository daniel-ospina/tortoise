-- Assertion suite for migration 20261229030000 (#17644, #17645): durable
-- eligibility anchor for memory-consolidation graphs.
--
-- NULL-safe assertions: IS DISTINCT FROM, JSON booleans compared via -> (not
-- ->>), required-field checks and FOUND after SELECTs. Covers:
--   1. argument validation (org/graph/namespace);
--   2. first anchor inserts and reports created=true / anchored=true;
--   3. repeat anchor preserves first_seen_at (created=false), even with a
--      later p_now — restarts/concurrent first sightings do not move the clock;
--   4. namespace identity mismatch is refused (identity_mismatch) without
--      overwriting the stored anchor;
--   5. grants: service_role only + RLS enabled.

INSERT INTO public.organizations (id, name, graph_name) VALUES
    ('elig-17644', 'elig-17644', 'org_elig-17644')
ON CONFLICT (id) DO NOTHING;
INSERT INTO public.graphs (id, org_id, name, kind, namespace, status) VALUES
    ('g_elig_old', 'elig-17644', 'old', 'custom', 'ns_elig_old', 'active'),
    ('g_elig_promoted', 'elig-17644', 'promoted', 'default', 'ns_elig_promoted', 'active')
ON CONFLICT (id) DO NOTHING;

DO $$
DECLARE
    t0 timestamptz := '2026-12-29T00:00:00+00'::timestamptz;
    r  jsonb;
    row public.memory_consolidation_eligibility%ROWTYPE;
    n  bigint;
BEGIN
    -- ── 1. Argument validation ───────────────────────────────────────────
    r := public.anchor_memory_consolidation_eligibility('', 'g_elig_old', 'ns_elig_old', t0);
    IF r IS NULL OR jsonb_typeof(r) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION '#17644: receipt must be a jsonb object: %', r;
    END IF;
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'missing_org_id' THEN
        RAISE EXCEPTION '#17644: missing org must be refused: %', r;
    END IF;
    r := public.anchor_memory_consolidation_eligibility('elig-17644', '', 'ns_elig_old', t0);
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

    -- ── 2. First anchor inserts ─────────────────────────────────────────
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_promoted', 'ns_elig_promoted', t0);
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'true'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t0
       OR (r ->> 'graph_namespace') IS DISTINCT FROM 'ns_elig_promoted' THEN
        RAISE EXCEPTION '#17644: first anchor wrong: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_promoted';
    IF NOT FOUND THEN
        RAISE EXCEPTION '#17644: eligibility row missing after anchor';
    END IF;
    IF row.graph_namespace IS DISTINCT FROM 'ns_elig_promoted'
       OR row.first_seen_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: stored eligibility wrong: %', row_to_json(row);
    END IF;

    -- ── 3. Repeat keeps the original first_seen_at ──────────────────────
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_promoted', 'ns_elig_promoted',
        t0 + interval '4 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'true'::jsonb
       OR (r -> 'created') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: repeat anchor must preserve first_seen_at: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_promoted';
    IF row.first_seen_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: repeat anchor moved first_seen_at: %', row_to_json(row);
    END IF;

    -- ── 4. Namespace identity mismatch is refused, stored anchor intact ─
    r := public.anchor_memory_consolidation_eligibility(
        'elig-17644', 'g_elig_promoted', 'ns_WRONG', t0 + interval '5 days');
    IF (r -> 'anchored') IS DISTINCT FROM 'false'::jsonb
       OR (r ->> 'reason') IS DISTINCT FROM 'identity_mismatch'
       OR (r ->> 'first_seen_at')::timestamptz IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: namespace mismatch must be refused: %', r;
    END IF;
    SELECT * INTO row FROM public.memory_consolidation_eligibility
     WHERE org_id = 'elig-17644' AND graph_id = 'g_elig_promoted';
    IF NOT FOUND OR row.graph_namespace IS DISTINCT FROM 'ns_elig_promoted'
       OR row.first_seen_at IS DISTINCT FROM t0 THEN
        RAISE EXCEPTION '#17644: refused anchor must not overwrite: %', row_to_json(row);
    END IF;

    -- ── 5. Grants: service_role only + RLS ──────────────────────────────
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
END $$;

DELETE FROM public.memory_consolidation_eligibility WHERE org_id = 'elig-17644';
DELETE FROM public.graphs WHERE org_id = 'elig-17644';
DELETE FROM public.organizations WHERE id = 'elig-17644';
