-- ============================================================================
-- SQL-level verification for migration 20261225000000 (#17316) — asymmetric
-- read_scope_mode/read_graph_ids schema + provision_api_key_v2 RPC.
--
-- HOW TO RUN (no Docker — PGlite harness):
--   npm --prefix supabase/tests/pglite run validate
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS tests;
CREATE OR REPLACE FUNCTION tests.assert(cond boolean, msg text)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF cond IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'ASSERTION FAILED: %', msg;
  END IF;
END $$;

DELETE FROM public.api_keys WHERE org_id LIKE 'org-17316%';
DELETE FROM public.graphs WHERE org_id LIKE 'org-17316%';
DELETE FROM public.organizations WHERE id LIKE 'org-17316%';

-- ── 1. Columns + defaults + constraints ────────────────────────────────────
SELECT tests.assert(
  (SELECT data_type FROM information_schema.columns
    WHERE table_schema='public' AND table_name='api_keys'
      AND column_name='read_scope_mode') = 'text',
  'api_keys.read_scope_mode is text');
SELECT tests.assert(
  (SELECT is_nullable FROM information_schema.columns
    WHERE table_schema='public' AND table_name='api_keys'
      AND column_name='read_scope_mode') = 'NO',
  'api_keys.read_scope_mode is NOT NULL');
SELECT tests.assert(
  (SELECT column_default FROM information_schema.columns
    WHERE table_schema='public' AND table_name='api_keys'
      AND column_name='read_scope_mode') = '''legacy''::text',
  'api_keys.read_scope_mode defaults to legacy');
SELECT tests.assert(
  (SELECT data_type FROM information_schema.columns
    WHERE table_schema='public' AND table_name='api_keys'
      AND column_name='read_graph_ids') = 'jsonb',
  'api_keys.read_graph_ids is jsonb');
SELECT tests.assert(
  (SELECT column_default FROM information_schema.columns
    WHERE table_schema='public' AND table_name='api_keys'
      AND column_name='read_graph_ids') = '''[]''::jsonb',
  'api_keys.read_graph_ids defaults to []');

INSERT INTO public.organizations (id, name, graph_name)
VALUES ('org-17316-a', 'Asym A', 'org_org-17316-a'),
       ('org-17316-b', 'Asym B', 'org_org-17316-b');

INSERT INTO public.graphs (id, org_id, name, kind, namespace, status)
VALUES ('g_17316a000000001', 'org-17316-a', 'primary', 'custom',
        'org_org-17316-a_g_17316a000000001', 'active'),
       ('g_17316a000000002', 'org-17316-a', 'extra', 'custom',
        'org_org-17316-a_g_17316a000000002', 'active'),
       ('g_17316a000000003', 'org-17316-a', 'deleted', 'custom',
        'org_org-17316-a_g_17316a000000003', 'deleted'),
       ('g_17316b000000001', 'org-17316-b', 'foreign', 'custom',
        'org_org-17316-b_g_17316b000000001', 'active');

DO $$
BEGIN
  INSERT INTO public.api_keys (id, org_id, lookup_hash, read_scope_mode)
  VALUES ('k17316-bad-mode', 'org-17316-a', 'lu17316-bad-mode', 'bogus');
  RAISE EXCEPTION 'invalid read_scope_mode was accepted';
EXCEPTION WHEN check_violation THEN NULL;
END $$;

DO $$
BEGIN
  INSERT INTO public.api_keys (id, org_id, lookup_hash, read_graph_ids)
  VALUES ('k17316-bad-array', 'org-17316-a', 'lu17316-bad-array',
          '{"g": 1}'::jsonb);
  RAISE EXCEPTION 'non-array read_graph_ids was accepted';
EXCEPTION WHEN check_violation THEN NULL;
END $$;

DO $$
BEGIN
  INSERT INTO public.api_keys (id, org_id, lookup_hash, read_scope_mode,
                               read_graph_ids)
  VALUES ('k17316-legacy-ids', 'org-17316-a', 'lu17316-legacy-ids',
          'legacy', '["g_17316a000000002"]'::jsonb);
  RAISE EXCEPTION 'legacy mode with non-empty read_graph_ids was accepted';
EXCEPTION WHEN check_violation THEN NULL;
END $$;

DO $$
BEGIN
  INSERT INTO public.api_keys (id, org_id, lookup_hash, read_scope_mode,
                               read_graph_ids)
  VALUES ('k17316-all-ids', 'org-17316-a', 'lu17316-all-ids',
          'all', '["g_17316a000000002"]'::jsonb);
  RAISE EXCEPTION 'all mode with non-empty read_graph_ids was accepted';
EXCEPTION WHEN check_violation THEN NULL;
END $$;

-- ── 2. provision_api_key unchanged; v2 versioned, service_role only ────────
SELECT tests.assert(
  (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='public' AND p.proname='provision_api_key') = 1,
  'provision_api_key still has exactly ONE overload');
SELECT tests.assert(
  (SELECT pg_catalog.oidvectortypes(p.proargtypes)
     FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='public' AND p.proname='provision_api_key')
  = 'text, text, text, text, text, text, timestamp with time zone, '
    'timestamp with time zone, text, text, jsonb, text, integer, integer, integer',
  'provision_api_key signature is byte-identical to pre-#17316');
SELECT tests.assert(
  (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    WHERE n.nspname='public' AND p.proname='provision_api_key_v2') = 1,
  'provision_api_key_v2 has exactly ONE overload');
SELECT tests.assert(
  NOT has_function_privilege('anon', 'public.provision_api_key_v2(text,text,text,text,text,text,timestamp with time zone,timestamp with time zone,text,text,jsonb,text,integer,integer,integer,text,jsonb)', 'EXECUTE'),
  'anon must NOT EXECUTE provision_api_key_v2');
SELECT tests.assert(
  NOT has_function_privilege('authenticated', 'public.provision_api_key_v2(text,text,text,text,text,text,timestamp with time zone,timestamp with time zone,text,text,jsonb,text,integer,integer,integer,text,jsonb)', 'EXECUTE'),
  'authenticated must NOT EXECUTE provision_api_key_v2');
SELECT tests.assert(
  has_function_privilege('service_role', 'public.provision_api_key_v2(text,text,text,text,text,text,timestamp with time zone,timestamp with time zone,text,text,jsonb,text,integer,integer,integer,text,jsonb)', 'EXECUTE'),
  'service_role must EXECUTE provision_api_key_v2');

DO $$
DECLARE
  v_def text;
BEGIN
  SELECT pg_get_functiondef(p.oid) INTO v_def
    FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
   WHERE n.nspname='public' AND p.proname='provision_api_key_v2';
  PERFORM tests.assert(v_def LIKE '%FOR NO KEY UPDATE%',
    'v2 preserves the organizations FOR NO KEY UPDATE lock');
  PERFORM tests.assert(v_def LIKE '%public.api_key_slot_count%',
    'v2 uses the shared api_key_slot_count predicate');
  PERFORM tests.assert(v_def LIKE '%COALESCE(p_cap_slot_credit, 0)%',
    'v2 preserves the NULL-safe cap_slot_credit gate');
  PERFORM tests.assert(v_def LIKE '%SECURITY DEFINER%',
    'v2 is SECURITY DEFINER');
  PERFORM tests.assert(v_def LIKE '%SET search_path TO ''''%'
                    OR v_def LIKE '%SET search_path = ''''%',
    'v2 pins an empty search_path');
END $$;

-- ── 3. v2 validation: atomic refusals + normalized success ─────────────────
DO $$
DECLARE
  v_org text := 'org-17316-a';
  v_now timestamptz := now();
  v_raised boolean;
  v_count integer;
BEGIN
  -- Invalid mode.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v1', 'lu17316-v1', 'tt_v1', 'provisioned', 'u17316',
      v_now, NULL, 'v1', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'bogus', '[]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects invalid read_scope_mode');

  -- Non-array ids.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v2', 'lu17316-v2', 'tt_v2', 'provisioned', 'u17316',
      v_now, NULL, 'v2', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '{"a":1}'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects non-array read_graph_ids');

  -- Non-string element.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v3', 'lu17316-v3', 'tt_v3', 'provisioned', 'u17316',
      v_now, NULL, 'v3', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '[1]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects non-string read_graph_ids elements');

  -- Empty string + literal default.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v4', 'lu17316-v4', 'tt_v4', 'provisioned', 'u17316',
      v_now, NULL, 'v4', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '[""]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects empty read_graph_ids elements');

  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v5', 'lu17316-v5', 'tt_v5', 'provisioned', 'u17316',
      v_now, NULL, 'v5', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '["default"]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects the literal default graph id');

  -- legacy/all require an empty read_graph_ids list.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v6', 'lu17316-v6', 'tt_v6', 'provisioned', 'u17316',
      v_now, NULL, 'v6', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'legacy', '["g_17316a000000002"]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects non-empty ids for legacy mode');

  -- Cross-org primary graph.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v7', 'lu17316-v7', 'tt_v7', 'provisioned', 'u17316',
      v_now, NULL, 'v7', 'g_17316b000000001', '[]'::jsonb, NULL, NULL, NULL, 0,
      'legacy', '[]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects a cross-org p_graph_id');

  -- Deleted primary graph.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v8', 'lu17316-v8', 'tt_v8', 'provisioned', 'u17316',
      v_now, NULL, 'v8', 'g_17316a000000003', '[]'::jsonb, NULL, NULL, NULL, 0,
      'legacy', '[]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects a soft-deleted p_graph_id');

  -- Cross-org read_graph_ids entry, and atomicity: nothing inserted.
  SELECT count(*) INTO v_count FROM public.api_keys WHERE org_id = v_org;
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v9', 'lu17316-v9', 'tt_v9', 'provisioned', 'u17316',
      v_now, NULL, 'v9', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '["g_17316b000000001"]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects a cross-org read_graph_ids entry');
  SELECT count(*) INTO v_count FROM public.api_keys WHERE org_id = v_org;
  PERFORM tests.assert(v_count = 0, 'a refused v2 mint inserts no row');

  -- Deleted read graph.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v10', 'lu17316-v10', 'tt_v10', 'provisioned', 'u17316',
      v_now, NULL, 'v10', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected', '["g_17316a000000003"]'::jsonb);
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects a soft-deleted read_graph_ids entry');

  -- Valid asymmetric mint; duplicate ids are normalized to a distinct sorted set.
  PERFORM public.provision_api_key_v2(
    v_org, 'k17316-v11', 'lu17316-v11', 'tk_v11', 'provisioned', 'u17316',
    v_now, NULL, 'v11', 'g_17316a000000001',
    '["graphs:read","graphs:write"]'::jsonb, NULL, NULL, NULL, 0,
    'selected', '["g_17316a000000002","g_17316a000000001","g_17316a000000002"]'::jsonb);
  PERFORM tests.assert(
    (SELECT read_scope_mode FROM public.api_keys WHERE id = 'k17316-v11') = 'selected',
    'v2 stores read_scope_mode=selected');
  PERFORM tests.assert(
    (SELECT read_graph_ids FROM public.api_keys WHERE id = 'k17316-v11')
      = '["g_17316a000000001","g_17316a000000002"]'::jsonb,
    'v2 deduplicates and sorts read_graph_ids');
  PERFORM tests.assert(
    (SELECT graph_id FROM public.api_keys WHERE id = 'k17316-v11')
      = 'g_17316a000000001',
    'v2 stores the primary graph binding');

  -- Exhausted grant (selected + empty ids + no primary) is stored, not widened.
  PERFORM public.provision_api_key_v2(
    v_org, 'k17316-v12', 'lu17316-v12', 'tk_v12', 'provisioned', 'u17316',
    v_now, NULL, 'v12', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
    'selected', '[]'::jsonb);
  PERFORM tests.assert(
    (SELECT read_scope_mode = 'selected' AND read_graph_ids = '[]'::jsonb
       FROM public.api_keys WHERE id = 'k17316-v12'),
    'v2 stores an exhausted selected grant verbatim');

  -- Cap gate + credit (org now has 2 keys; cap=2 refuses, credit=1 admits).
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v13', 'lu17316-v13', 'tt_v13', 'provisioned', 'u17316',
      v_now, NULL, 'v13', NULL, '[]'::jsonb, NULL, NULL, 2, 0,
      'legacy', '[]'::jsonb);
  EXCEPTION WHEN OTHERS THEN
    v_raised := true;
    PERFORM tests.assert(SQLERRM LIKE '%provision_api_key_v2: key cap reached%',
      'v2 cap refusal carries its reason: ' || SQLERRM);
  END;
  PERFORM tests.assert(v_raised, 'v2 refuses at the cap');
  PERFORM public.provision_api_key_v2(
    v_org, 'k17316-v14', 'lu17316-v14', 'tt_v14', 'provisioned', 'u17316',
    v_now, NULL, 'v14', NULL, '[]'::jsonb, NULL, NULL, 2, 1,
    'legacy', '[]'::jsonb);
  PERFORM tests.assert(
    (SELECT count(*) FROM public.api_keys WHERE id = 'k17316-v14') = 1,
    'v2 cap_slot_credit=1 admits a replacement mint at the cap');

  -- Too many read ids (>50) is rejected before graph validation.
  v_raised := false;
  BEGIN
    PERFORM public.provision_api_key_v2(
      v_org, 'k17316-v15', 'lu17316-v15', 'tt_v15', 'provisioned', 'u17316',
      v_now, NULL, 'v15', NULL, '[]'::jsonb, NULL, NULL, NULL, 0,
      'selected',
      (SELECT jsonb_agg('g_17316cap' || lpad(i::text, 8, '0'))
         FROM generate_series(1, 51) AS i));
  EXCEPTION WHEN OTHERS THEN v_raised := true;
  END;
  PERFORM tests.assert(v_raised, 'v2 rejects more than 50 read_graph_ids entries');
END $$;

DELETE FROM public.api_keys WHERE org_id LIKE 'org-17316%';
DELETE FROM public.graphs WHERE org_id LIKE 'org-17316%';
DELETE FROM public.organizations WHERE id LIKE 'org-17316%';
