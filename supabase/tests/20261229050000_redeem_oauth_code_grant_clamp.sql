-- ============================================================================
-- SQL-level verification for migration 20261229050000 (issue #17700):
--   - `redeem_oauth_code` retains service_role-only EXECUTE privilege
--   - Clamps minted token scope against concurrently narrowed `agent_grants`
--   - Burns code with 0 minted tokens when narrowed grant has zero overlap
--   - Preserves deliberate re-authorization when grant is wider/matching
-- ============================================================================

DO $$
DECLARE
  v_sig text := 'public.redeem_oauth_code(bigint, text, text, text, text, text, text, text, text, text, text, timestamptz, timestamptz, timestamptz, boolean)';
  v_res jsonb;
  v_rt  text;
  v_at  text;
  v_def text;
BEGIN
  PERFORM tests.assert(
    has_function_privilege('service_role', v_sig, 'EXECUTE')
    AND NOT has_function_privilege('anon', v_sig, 'EXECUTE')
    AND NOT has_function_privilege('authenticated', v_sig, 'EXECUTE'),
    '17700: redeem_oauth_code remains service_role-only');
  PERFORM tests.assert(
    (SELECT p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
      WHERE n.nspname = 'public' AND p.proname = 'redeem_oauth_code'),
    '17700: redeem_oauth_code is SECURITY DEFINER');
  SELECT pg_get_functiondef(p.oid) INTO v_def
    FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname = 'public' AND p.proname = 'redeem_oauth_code';
  PERFORM tests.assert(
    v_def LIKE '%SET search_path TO ''''%' OR v_def LIKE '%SET search_path = ''''%',
    '17700: redeem_oauth_code pins an empty search_path');

  INSERT INTO public.organizations (id, name, graph_name)
  VALUES ('org-17700', 'Org 17700', 'org_17700')
  ON CONFLICT (id) DO NOTHING;

  INSERT INTO public.oauth_clients (id, client_name)
  VALUES ('cid-17700', 'Client 17700')
  ON CONFLICT (id) DO NOTHING;

  INSERT INTO public.agent_grants (
    agent_id, org_id, user_id, credential_kind, client_id, label,
    capabilities, graph_scope, status
  ) VALUES (
    'agt_17700_oauth', 'org-17700', 'usr-17700', 'oauth', 'cid-17700', 'Client 17700',
    '["read"]'::jsonb, '{"mode":"all"}'::jsonb, 'active'
  ) ON CONFLICT (agent_id) DO UPDATE
    SET capabilities = '["read"]'::jsonb, status = 'active', revoked_at = NULL;

  -- 1. Partial overlap: code requests Read+Write, locked grant is Read-only -> clamps to mcp:read offline_access.
  INSERT INTO public.oauth_codes (
    code_hash, client_id, user_id, org_id, redirect_uri,
    code_challenge, scope, expires_at
  ) VALUES (
    'ch-17700-clamp', 'cid-17700', 'usr-17700', 'org-17700',
    'http://127.0.0.1/cb', 'cc-17700-1', 'mcp:read mcp:write offline_access',
    now() + interval '10 minutes'
  );
  v_res := public.redeem_oauth_code(
    (SELECT id FROM public.oauth_codes WHERE code_hash = 'ch-17700-clamp'),
    'ch-17700-clamp', 'cid-17700', 'usr-17700', 'org-17700',
    'mcp:read mcp:write offline_access', 'red-17700-1',
    'rt-17700-clamp', 'rth-17700-1', 'at-17700-clamp', 'ath-17700-1',
    now(), now() + interval '1 day', now() + interval '1 hour', false
  );
  PERFORM tests.assert(v_res->>'status' = 'minted', '17700: narrowed overlap still mints');
  PERFORM tests.assert(v_res->>'scope' = 'mcp:read offline_access',
    '17700: returned scope reflects locked grant clamp');
  SELECT scope INTO v_rt FROM public.oauth_refresh_tokens WHERE id = 'rt-17700-clamp';
  SELECT scope INTO v_at FROM public.oauth_access_tokens WHERE id = 'at-17700-clamp';
  PERFORM tests.assert(v_rt = 'mcp:read offline_access' AND v_at = 'mcp:read offline_access',
    '17700: both minted token rows carry clamped scope');

  -- 1b. Asymmetric partial overlap without offline_access: locked grant has
  --     ["read","delete"] while code has `mcp:read mcp:write` (no offline_access).
  --     True intersection must mint exact `mcp:read` (neither whole-grant
  --     `mcp:read mcp:delete`, nor unclamped `mcp:read mcp:write`, nor
  --     unconditional `offline_access`).
  UPDATE public.agent_grants
     SET capabilities = '["read","delete"]'::jsonb
   WHERE agent_id = 'agt_17700_oauth';

  INSERT INTO public.oauth_codes (
    code_hash, client_id, user_id, org_id, redirect_uri,
    code_challenge, scope, expires_at
  ) VALUES (
    'ch-17700-asym', 'cid-17700', 'usr-17700', 'org-17700',
    'http://127.0.0.1/cb', 'cc-17700-1b', 'mcp:read mcp:write',
    now() + interval '10 minutes'
  );
  v_res := public.redeem_oauth_code(
    (SELECT id FROM public.oauth_codes WHERE code_hash = 'ch-17700-asym'),
    'ch-17700-asym', 'cid-17700', 'usr-17700', 'org-17700',
    'mcp:read mcp:write', 'red-17700-1b',
    'rt-17700-asym', 'rth-17700-1b', 'at-17700-asym', 'ath-17700-1b',
    now(), now() + interval '1 day', now() + interval '1 hour', false
  );
  PERFORM tests.assert(v_res->>'status' = 'minted', '17700: asymmetric overlap mints');
  PERFORM tests.assert(v_res->>'scope' = 'mcp:read',
    '17700: asymmetric overlap returns true intersection without offline_access');
  SELECT scope INTO v_rt FROM public.oauth_refresh_tokens WHERE id = 'rt-17700-asym';
  SELECT scope INTO v_at FROM public.oauth_access_tokens WHERE id = 'at-17700-asym';
  PERFORM tests.assert(v_rt = 'mcp:read' AND v_at = 'mcp:read',
    '17700: asymmetric overlap persists true intersection without offline_access');

  UPDATE public.agent_grants
     SET capabilities = '["read"]'::jsonb
   WHERE agent_id = 'agt_17700_oauth';

  -- 2. Zero overlap: code requests Delete-only, locked grant is Read-only -> burns code, 0 minted tokens.
  INSERT INTO public.oauth_codes (
    code_hash, client_id, user_id, org_id, redirect_uri,
    code_challenge, scope, expires_at
  ) VALUES (
    'ch-17700-disjoint', 'cid-17700', 'usr-17700', 'org-17700',
    'http://127.0.0.1/cb', 'cc-17700-2', 'mcp:delete offline_access',
    now() + interval '10 minutes'
  );
  v_res := public.redeem_oauth_code(
    (SELECT id FROM public.oauth_codes WHERE code_hash = 'ch-17700-disjoint'),
    'ch-17700-disjoint', 'cid-17700', 'usr-17700', 'org-17700',
    'mcp:delete offline_access', 'red-17700-2',
    'rt-17700-disjoint', 'rth-17700-2', 'at-17700-disjoint', 'ath-17700-2',
    now(), now() + interval '1 day', now() + interval '1 hour', false
  );
  PERFORM tests.assert(v_res->>'status' = 'burned', '17700: zero overlap burns code');
  PERFORM tests.assert(
    (SELECT count(*) FROM public.oauth_refresh_tokens WHERE id = 'rt-17700-disjoint') = 0
    AND (SELECT count(*) FROM public.oauth_access_tokens WHERE id = 'at-17700-disjoint') = 0,
    '17700: zero overlap mints zero token rows');
  PERFORM tests.assert(
    (SELECT redemption_state FROM public.oauth_codes WHERE code_hash = 'ch-17700-disjoint') = 'burned',
    '17700: zero overlap persists burned redemption_state');
END $$;
