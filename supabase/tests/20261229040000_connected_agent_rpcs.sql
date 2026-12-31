-- ============================================================================
-- SQL-level verification for migration 20261229040000 (issues #17666, #17583)
-- Atomic connected-agent grant PATCH/DELETE RPC, shared OAuth agent lock with
-- rotate_oauth_refresh / redeem_oauth_code, locked-row validation & clamping,
-- accurate first-edit before-snapshots, transactional audit persistence, and
-- POST-body OAuth client batch lookup RPC.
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

-- ── 1. Least-privilege EXECUTE posture (RPCs + private helpers) ─────────────
DO $$
DECLARE
  v_rpc_sig    text := 'public.patch_connected_agent_grant(text, text, text, text, text, text, text, jsonb, jsonb, text, timestamptz, boolean, boolean, boolean, boolean, jsonb, boolean, boolean, jsonb, jsonb, jsonb)';
  v_rot_sig    text := 'public.rotate_oauth_refresh(text, text, text, text, text, timestamptz, timestamptz, timestamptz)';
  v_redeem_sig text := 'public.redeem_oauth_code(bigint, text, text, text, text, text, text, text, text, text, text, timestamptz, timestamptz, timestamptz, boolean)';
BEGIN
  PERFORM tests.assert(
    has_function_privilege('anon', v_rpc_sig, 'EXECUTE') = false,
    '17666: anon cannot execute patch_connected_agent_grant');
  PERFORM tests.assert(
    has_function_privilege('authenticated', v_rpc_sig, 'EXECUTE') = false,
    '17666: authenticated cannot execute patch_connected_agent_grant');
  PERFORM tests.assert(
    has_function_privilege('service_role', v_rpc_sig, 'EXECUTE') = true,
    '17666: service_role can execute patch_connected_agent_grant');
  PERFORM tests.assert(
    has_function_privilege('anon', 'public.get_oauth_clients_by_ids(text[])', 'EXECUTE') = false
    AND has_function_privilege('authenticated', 'public.get_oauth_clients_by_ids(text[])', 'EXECUTE') = false
    AND has_function_privilege('service_role', 'public.get_oauth_clients_by_ids(text[])', 'EXECUTE') = true,
    '17666: get_oauth_clients_by_ids is service_role-only');
  PERFORM tests.assert(
    has_function_privilege('anon', v_rot_sig, 'EXECUTE') = false
    AND has_function_privilege('authenticated', v_rot_sig, 'EXECUTE') = false
    AND has_function_privilege('service_role', v_rot_sig, 'EXECUTE') = true,
    '17666: updated rotate_oauth_refresh remains service_role-only');
  PERFORM tests.assert(
    has_function_privilege('anon', v_redeem_sig, 'EXECUTE') = false
    AND has_function_privilege('authenticated', v_redeem_sig, 'EXECUTE') = false
    AND has_function_privilege('service_role', v_redeem_sig, 'EXECUTE') = true,
    '17666: updated redeem_oauth_code remains service_role-only');
  PERFORM tests.assert(
    has_function_privilege('anon', 'public._oauth_agent_xact_lock(text, text, text)', 'EXECUTE') = false
    AND has_function_privilege('authenticated', 'public._oauth_agent_xact_lock(text, text, text)', 'EXECUTE') = false,
    '17666: private helper _oauth_agent_xact_lock revoked from anon/authenticated');
  PERFORM tests.assert(
    has_function_privilege('anon', 'public._clamp_graph_scope_to_caps(jsonb, text[])', 'EXECUTE') = false
    AND has_function_privilege('authenticated', 'public._clamp_graph_scope_to_caps(jsonb, text[])', 'EXECUTE') = false,
    '17666: private helper _clamp_graph_scope_to_caps revoked from anon/authenticated');
END $$;

-- ── 2. Fixtures ─────────────────────────────────────────────────────────────
INSERT INTO public.organizations (id, name, graph_name)
VALUES ('org-17666', 'Org 17666', 'org_17666')
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.api_keys (id, org_id, lookup_hash, scopes)
VALUES ('key-17666-a', 'org-17666', 'hash-17666-a', '["graphs:read","graphs:write"]'::jsonb),
       ('key-17666-rev', 'org-17666', 'hash-17666-rev', '["graphs:read","graphs:write"]'::jsonb)
ON CONFLICT (id) DO NOTHING;

UPDATE public.api_keys SET revoked_at = now() WHERE id = 'key-17666-rev';

-- ── 3. First-edit audit history (R4-F3), locked-row graph clamping (R3-F1),
--       collapsed mode=all stale rejection (R4-F2), & API-key ceiling ──────
DO $$
DECLARE
  v_res      jsonb;
  v_ts       timestamptz := '2026-12-28T12:00:00Z'::timestamptz;
  v_scopes   jsonb;
  v_failed   boolean := false;
  v_aud_cnt  integer;
  v_aud_det  jsonb;
BEGIN
  -- First-ever graph edit on a key with NO existing agent_grants row:
  -- initial scope was {"mode":"all"}, narrowed to Graph A + Space sp_1.
  -- Audit `before.graph_scope` MUST record {"mode":"all"}, NOT Graph A!
  v_res := public.patch_connected_agent_grant(
    'agt_17666_key_a', 'org-17666', 'usr-17666', 'api_key',
    NULL, 'key-17666-a', 'Initial Label',
    '["read","write"]'::jsonb,
    '{"mode":"selected","graphs":{"g_a":["read","write"]},"spaces":{"g_a":{"sp_1":{"actions":["read","write"],"allow_raw_sources":true}}}}'::jsonb,
    'active', v_ts,
    true, true, true, false,
    '["read","write","delete","share_internal","share_external"]'::jsonb,
    true, false,
    '{"id":"aud-17666-1","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_key_a","detail":{"kind":"api_key"}}'::jsonb,
    '["read","write"]'::jsonb,
    '{"mode":"all"}'::jsonb
  );
  PERFORM tests.assert(v_res->>'status' = 'active', '17666: initial insert active');
  PERFORM tests.assert((v_res->>'audit_persisted')::boolean = true, '17666: audit persisted');
  PERFORM tests.assert(v_res->'before'->'graph_scope' = '{"mode":"all"}'::jsonb,
    '17666: first graph edit returns original mode=all in before snapshot');
  SELECT detail INTO v_aud_det FROM public.audit_events WHERE id = 'aud-17666-1';
  PERFORM tests.assert(v_aud_det->'before'->'graph_scope' = '{"mode":"all"}'::jsonb,
    '17666: first graph edit persists original mode=all in audit_events.detail.before');
  PERFORM tests.assert(v_aud_det->'after'->'graph_scope'->'graphs' = '{"g_a":["read","write"]}'::jsonb,
    '17666: first graph edit persists new Graph A in audit_events.detail.after');

  -- Non-all first-edit initial scope: proves `p_initial_graph_scope` is
  -- honored rather than falling back to {"mode":"all"}.
  INSERT INTO public.api_keys (id, org_id, lookup_hash, scopes)
  VALUES ('key-17666-sel', 'org-17666', 'hash-17666-sel', '["graphs:read","graphs:write"]'::jsonb)
  ON CONFLICT (id) DO NOTHING;

  v_res := public.patch_connected_agent_grant(
    'agt_17666_key_sel', 'org-17666', 'usr-17666', 'api_key',
    NULL, 'key-17666-sel', 'Selected Initial',
    '["read","write"]'::jsonb,
    '{"mode":"selected","graphs":{"g_next":["read","write"]}}'::jsonb,
    'active', v_ts,
    true, true, true, false,
    '["read","write","delete","share_internal","share_external"]'::jsonb,
    true, false,
    '{"id":"aud-17666-sel","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_key_sel","detail":{"kind":"api_key"}}'::jsonb,
    '["read","write"]'::jsonb,
    '{"mode":"selected","graphs":{"g_init":["read"]}}'::jsonb
  );
  PERFORM tests.assert(
    v_res->'before'->'graph_scope' = '{"mode":"selected","graphs":{"g_init":["read"]}}'::jsonb,
    '17666: first graph edit returns non-all p_initial_graph_scope in before snapshot');
  SELECT detail INTO v_aud_det FROM public.audit_events WHERE id = 'aud-17666-sel';
  PERFORM tests.assert(
    v_aud_det->'before'->'graph_scope' = '{"mode":"selected","graphs":{"g_init":["read"]}}'::jsonb,
    '17666: first graph edit persists non-all p_initial_graph_scope in audit_events.detail.before');

  -- Concurrent edit changes graph selection to Graph B + pauses + updates label/last_used_at
  UPDATE public.agent_grants
     SET label = 'Concurrent Label',
         last_used_at = '2026-12-28T11:22:33Z'::timestamptz,
         status = 'paused',
         graph_scope = '{"mode":"selected","graphs":{"g_b":["read","write"]},"spaces":{"g_b":{"sp_2":{"actions":["read","write"],"allow_raw_sources":true}}}}'::jsonb
   WHERE agent_id = 'agt_17666_key_a';

  -- Capability-only PATCH (p_update_graph_scope=false, p_update_status=false)
  -- carries stale Graph A fallback, yet MUST keep Graph B + Space sp_2 clamped
  -- to ["read"], preserve paused/label/last_used_at, and narrow api_keys.scopes.
  v_res := public.patch_connected_agent_grant(
    'agt_17666_key_a', 'org-17666', 'usr-17666', 'api_key',
    NULL, 'key-17666-a', 'Stale Label',
    '["read"]'::jsonb,
    '{"mode":"selected","graphs":{"g_a":["read"]}}'::jsonb,
    'active', v_ts,
    true, false, false, false,
    '["read","write","delete","share_internal","share_external"]'::jsonb,
    true, false,
    '{"id":"aud-17666-2","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_key_a","detail":{"kind":"api_key"}}'::jsonb
  );
  PERFORM tests.assert(v_res->>'status' = 'paused', '17666: omitted status preserves concurrent pause');
  PERFORM tests.assert(v_res->>'label' = 'Concurrent Label', '17666: preserves concurrent label');
  PERFORM tests.assert(
    (v_res->>'last_used_at')::timestamptz = '2026-12-28T11:22:33Z'::timestamptz,
    '17666: preserves exact concurrent last_used_at timestamp');
  PERFORM tests.assert(v_res->'graph_scope'->'graphs' = '{"g_b":["read"]}'::jsonb,
    '17666: capability-only PATCH keeps concurrent Graph B selection clamped to read');
  PERFORM tests.assert(v_res->'graph_scope'->'spaces'->'g_b'->'sp_2' = '{"actions":["read"],"allow_raw_sources":true}'::jsonb,
    '17666: capability-only PATCH keeps concurrent Space selection clamped cleanly');
  SELECT scopes INTO v_scopes FROM public.api_keys WHERE id = 'key-17666-a';
  PERFORM tests.assert(v_scopes = '["graphs:read"]'::jsonb, '17666: api_keys scopes updated atomically');

  -- Stale explicit ["read","write"] PATCH after api_keys was narrowed to ["graphs:read"]
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17666_key_a', 'org-17666', 'usr-17666', 'api_key',
      NULL, 'key-17666-a', 'Stale',
      '["read","write"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', v_ts,
      true, false, false, false,
      '["read","write","delete"]'::jsonb, true, false,
      '{"id":"aud-17666-rejected","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_key_a","detail":{"kind":"api_key"}}'::jsonb
    );
  EXCEPTION WHEN OTHERS THEN
    v_failed := (SQLERRM LIKE '%api_key_scope_exceeded%');
  END;
  PERFORM tests.assert(v_failed, '17666: stale read/write PATCH against read-only API key raises api_key_scope_exceeded');
  SELECT count(*) INTO v_aud_cnt FROM public.audit_events WHERE id = 'aud-17666-rejected';
  PERFORM tests.assert(v_aud_cnt = 0, '17666: rejected PATCH rolls back transactional audit event');

  -- R4-F2: explicit full-graph matrix collapsed to {"mode":"all"} with
  -- p_required_graph_actions=['read','write'] MUST still be rejected when the
  -- locked grant is read-only!
  v_failed := false;
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17666_key_a', 'org-17666', 'usr-17666', 'api_key',
      NULL, 'key-17666-a', 'Stale',
      '["read","write"]'::jsonb,
      '{"mode":"all"}'::jsonb,
      'active', v_ts,
      false, true, false, false,
      '["read","write","delete"]'::jsonb, true, false, NULL,
      '["read","write"]'::jsonb,
      NULL
    );
  EXCEPTION WHEN OTHERS THEN
    v_failed := (SQLERRM LIKE '%graph_actions_exceed_capabilities%');
  END;
  PERFORM tests.assert(v_failed, '17666: collapsed mode=all explicit matrix exceeding locked caps raises');
END $$;

-- ── 4. Atomic rollback when api_keys target is already revoked ──────────────
DO $$
DECLARE
  v_failed  boolean := false;
  v_caps    jsonb;
  v_aud_cnt integer;
BEGIN
  INSERT INTO public.agent_grants (
    agent_id, org_id, user_id, credential_kind, key_id, label,
    capabilities, graph_scope, status
  ) VALUES (
    'agt_17666_rev', 'org-17666', 'usr-17666', 'api_key', 'key-17666-rev', 'Rev Key',
    '["read","write"]'::jsonb, '{"mode":"all"}'::jsonb, 'active'
  );
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17666_rev', 'org-17666', 'usr-17666', 'api_key',
      NULL, 'key-17666-rev', 'Rev Key',
      '["read"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', now(),
      true, false, false, false,
      '["read","write"]'::jsonb, true, false,
      '{"id":"aud-17666-rev-fail","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_rev","detail":{}}'::jsonb
    );
  EXCEPTION WHEN OTHERS THEN
    v_failed := true;
  END;
  PERFORM tests.assert(v_failed, '17666: revoked api_key PATCH raises');
  SELECT capabilities INTO v_caps FROM public.agent_grants WHERE agent_id = 'agt_17666_rev';
  PERFORM tests.assert(v_caps = '["read","write"]'::jsonb, '17666: agent_grants rolled back on api_key failure');
  SELECT count(*) INTO v_aud_cnt FROM public.audit_events WHERE id = 'aud-17666-rev-fail';
  PERFORM tests.assert(v_aud_cnt = 0, '17666: audit_events rolled back on api_key failure');
END $$;

-- ── 5. OAuth locked-token reconciliation, rotate_oauth_refresh lock parity,
--       CIMD POST lookup, & transactional DELETE audit + idempotent retry ──
DO $$
DECLARE
  v_long_cid text := 'https://agent.example.com/' || repeat('a', 2022);
  v_failed   boolean := false;
  v_at_scope text;
  v_rt_scope text;
  v_clients  jsonb;
  v_res      jsonb;
  v_rot      jsonb;
  v_aud_cnt  integer;
BEGIN
  PERFORM tests.assert(length(v_long_cid) = 2048, '17666: CIMD fixture exercises full 2,048-char boundary');
  INSERT INTO public.oauth_clients (id, client_name, client_secret_hash)
  VALUES (v_long_cid, 'Long CIMD Agent', 'secret-hash-must-not-leak'),
         ('cid-revoked-17666', 'Revoked Client', 'secret-hash-2')
  ON CONFLICT (id) DO NOTHING;
  UPDATE public.oauth_clients SET revoked_at = now() WHERE id = 'cid-revoked-17666';

  v_clients := public.get_oauth_clients_by_ids(ARRAY[v_long_cid, 'cid-revoked-17666']);
  PERFORM tests.assert(jsonb_array_length(v_clients) = 1, '17666: get_oauth_clients_by_ids returns active CIMD only');
  PERFORM tests.assert(
    length(v_clients->0->>'id') = 2048 AND v_clients->0->>'id' = v_long_cid,
    '17666: 2,048-char CIMD id round-trips verbatim');
  PERFORM tests.assert(NOT (v_clients->0 ? 'client_secret_hash'), '17666: client_secret_hash never returned');

  INSERT INTO public.oauth_access_tokens (id, token_hash, client_id, user_id, org_id, scope, expires_at)
  VALUES ('at-17666', 'ath-17666', v_long_cid, 'usr-17666', 'org-17666', 'mcp:read', now() + interval '1 hour');
  INSERT INTO public.oauth_refresh_tokens (id, token_hash, client_id, user_id, org_id, scope, expires_at)
  VALUES ('rt-17666', 'rth-17666', v_long_cid, 'usr-17666', 'org-17666', 'mcp:read offline_access', now() + interval '1 day');
  INSERT INTO public.agent_grants (
    agent_id, org_id, user_id, credential_kind, client_id, label,
    capabilities, graph_scope, status
  ) VALUES (
    'agt_17666_oauth', 'org-17666', 'usr-17666', 'oauth', v_long_cid, 'Long CIMD Agent',
    '["read"]'::jsonb, '{"mode":"all"}'::jsonb, 'active'
  );

  v_res := public.patch_connected_agent_grant(
    'agt_17666_oauth', 'org-17666', 'usr-17666', 'oauth',
    v_long_cid, NULL, 'Long CIMD Agent',
    '["read","write"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', now(),
    true, false, false, false,
    '["read","write","delete"]'::jsonb, true, false,
    '{"id":"aud-17666-oauth-rw","actor_user_id":"usr-17666","operation":"agent_scope_update","resource_type":"agent","resource_id":"agt_17666_oauth","detail":{"kind":"oauth"}}'::jsonb
  );
  SELECT scope INTO v_at_scope FROM public.oauth_access_tokens WHERE id = 'at-17666';
  SELECT scope INTO v_rt_scope FROM public.oauth_refresh_tokens WHERE id = 'rt-17666';
  PERFORM tests.assert(v_res->'capabilities' = '["read","write"]'::jsonb, '17666: oauth grant updated');
  PERFORM tests.assert(v_at_scope = 'mcp:read mcp:write', '17666: locked access token reconciled to mcp:read mcp:write');
  PERFORM tests.assert(v_rt_scope = 'mcp:read mcp:write offline_access', '17666: locked refresh token reconciled preserving offline_access');

  -- Rotation inherits updated read+write scope cleanly under shared lock
  v_rot := public.rotate_oauth_refresh(
    'rt-17666', 'rt-17666-2', 'rth-17666-2', 'at-17666-2', 'ath-17666-2',
    now(), now() + interval '1 day', now() + interval '1 hour'
  );
  PERFORM tests.assert(v_rot->>'status' = 'rotated', '17666: rotate_oauth_refresh succeeds under shared lock');
  PERFORM tests.assert(v_rot->>'scope' = 'mcp:read mcp:write offline_access',
    '17666: rotated token inherits read+write scope');

  -- Atomic revoke + transactional audit_events persistence
  v_res := public.patch_connected_agent_grant(
    'agt_17666_oauth', 'org-17666', 'usr-17666', 'oauth',
    v_long_cid, NULL, 'Long CIMD Agent',
    '["read","write"]'::jsonb, '{"mode":"all"}'::jsonb, 'revoked', now(),
    false, false, true, false,
    '["read","write","delete"]'::jsonb, true, true,
    '{"id":"aud-17666-del-1","actor_user_id":"usr-17666","operation":"agent_revoke","resource_type":"agent","resource_id":"agt_17666_oauth","detail":{"kind":"oauth"}}'::jsonb
  );
  PERFORM tests.assert((v_res->>'already_revoked')::boolean = false, '17666: first revoke is not already_revoked');
  PERFORM tests.assert((v_res->>'audit_persisted')::boolean = true, '17666: revoke audit persisted atomically');
  PERFORM tests.assert(
    (SELECT revoked_at FROM public.oauth_access_tokens WHERE id = 'at-17666-2') IS NOT NULL
    AND (SELECT revoked_at FROM public.oauth_refresh_tokens WHERE id = 'rt-17666-2') IS NOT NULL,
    '17666: revoke_credential revokes rotated access and refresh tokens');

  -- Rotation against revoked refresh token returns not_claimable
  v_rot := public.rotate_oauth_refresh(
    'rt-17666-2', 'rt-17666-3', 'rth-17666-3', 'at-17666-3', 'ath-17666-3',
    now(), now() + interval '1 day', now() + interval '1 hour'
  );
  PERFORM tests.assert(v_rot->>'status' = 'not_claimable', '17666: revoked refresh token cannot rotate');

  -- Code redemption against revoked OAuth grant burns the code and mints 0 rows
  INSERT INTO public.oauth_codes (
    code_hash, client_id, user_id, org_id, redirect_uri,
    code_challenge, scope, expires_at
  ) VALUES (
    'ch-revoked-17666', v_long_cid, 'usr-17666', 'org-17666',
    'http://127.0.0.1/cb', 'cc-rev-17666', 'mcp:read offline_access',
    now() + interval '10 minutes'
  );
  v_rot := public.redeem_oauth_code(
    (SELECT id FROM public.oauth_codes WHERE code_hash = 'ch-revoked-17666'),
    'ch-revoked-17666', v_long_cid, 'usr-17666', 'org-17666',
    'mcp:read offline_access', 'red-rev-17666',
    'rt-rev-mint', 'rth-rev-mint', 'at-rev-mint', 'ath-rev-mint',
    now(), now() + interval '1 day', now() + interval '1 hour', false
  );
  PERFORM tests.assert(v_rot->>'status' = 'burned', '17666: redeem_oauth_code burns code on revoked grant');
  PERFORM tests.assert(
    (SELECT count(*) FROM public.oauth_refresh_tokens WHERE id = 'rt-rev-mint') = 0
    AND (SELECT count(*) FROM public.oauth_access_tokens WHERE id = 'at-rev-mint') = 0,
    '17666: redeem_oauth_code mints zero tokens on revoked grant');

  -- Idempotent retry after lost response returns already_revoked=true without
  -- duplicating audit_events.
  v_res := public.patch_connected_agent_grant(
    'agt_17666_oauth', 'org-17666', 'usr-17666', 'oauth',
    v_long_cid, NULL, 'Long CIMD Agent',
    '["read","write"]'::jsonb, '{"mode":"all"}'::jsonb, 'revoked', now(),
    false, false, true, false,
    '["read","write","delete"]'::jsonb, true, true,
    '{"id":"aud-17666-del-retry","actor_user_id":"usr-17666","operation":"agent_revoke","resource_type":"agent","resource_id":"agt_17666_oauth","detail":{"kind":"oauth"}}'::jsonb
  );
  PERFORM tests.assert((v_res->>'already_revoked')::boolean = true, '17666: retry returns already_revoked=true');
  PERFORM tests.assert((v_res->>'audit_persisted')::boolean = false, '17666: retry does not duplicate audit');
  SELECT count(*) INTO v_aud_cnt
    FROM public.audit_events
   WHERE resource_id = 'agt_17666_oauth' AND operation = 'agent_revoke';
  PERFORM tests.assert(v_aud_cnt = 1, '17666: exactly one transactional agent_revoke audit row across retry');

  -- Revoked grant cannot be resurrected
  v_failed := false;
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17666_oauth', 'org-17666', 'usr-17666', 'oauth',
      v_long_cid, NULL, 'Long CIMD Agent',
      '["read"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', now(),
      true, false, true, false,
      '["read","write"]'::jsonb, true, false, NULL
    );
  EXCEPTION WHEN OTHERS THEN
    v_failed := (SQLERRM LIKE '%agent_grant_revoked%');
  END;
  PERFORM tests.assert(v_failed, '17666: revoked grant cannot be resurrected');

  -- Deliberate re-authorization reactivates agent_grants before code issuance
  -- and permits redeem_oauth_code to mint; if the active grant is narrower than
  -- the code's scope (e.g. concurrent PATCH narrowing), minted tokens clamp to
  -- the locked grant ceiling.
  UPDATE public.agent_grants
     SET status = 'active', revoked_at = NULL, capabilities = '["read"]'::jsonb
   WHERE agent_id = 'agt_17666_oauth';

  INSERT INTO public.oauth_codes (
    code_hash, client_id, user_id, org_id, redirect_uri,
    code_challenge, scope, expires_at
  ) VALUES (
    'ch-reauth-17666', v_long_cid, 'usr-17666', 'org-17666',
    'http://127.0.0.1/cb', 'cc-reauth-17666', 'mcp:read mcp:write offline_access',
    now() + interval '10 minutes'
  );
  v_rot := public.redeem_oauth_code(
    (SELECT id FROM public.oauth_codes WHERE code_hash = 'ch-reauth-17666'),
    'ch-reauth-17666', v_long_cid, 'usr-17666', 'org-17666',
    'mcp:read mcp:write offline_access', 'red-reauth-17666',
    'rt-reauth-mint', 'rth-reauth-mint', 'at-reauth-mint', 'ath-reauth-mint',
    now(), now() + interval '1 day', now() + interval '1 hour', false
  );
  PERFORM tests.assert(v_rot->>'status' = 'minted', '17666: deliberate reauthorization permits redeem_oauth_code mint');
  PERFORM tests.assert(v_rot->>'scope' = 'mcp:read offline_access',
    '17666: redeem_oauth_code clamps minted scope to locked narrowed agent_grants');
  SELECT scope INTO v_rt_scope FROM public.oauth_refresh_tokens WHERE id = 'rt-reauth-mint';
  SELECT scope INTO v_at_scope FROM public.oauth_access_tokens WHERE id = 'at-reauth-mint';
  PERFORM tests.assert(v_rt_scope = 'mcp:read offline_access' AND v_at_scope = 'mcp:read offline_access',
    '17666: minted refresh and access rows both persist clamped scope');
END $$;
