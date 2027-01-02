-- ============================================================================
-- PGlite Suite: 20270102005000_patch_connected_agent_empty_scopes_non_legacy
-- (#17846)
--
-- Verifies that narrowing a non-delegated API key (`delegation_depth IS NULL`)
-- down to zero capabilities never writes `(delegation_depth = NULL, scopes = [])`
-- (which `_actions_from_api_scopes` and `resolve_api_key` classify as
-- `legacy_full_access`), while preserving legacy full-access on non-narrowing
-- edits and preserving `delegation_depth IS NULL` when non-data extra scopes
-- (e.g. `keys:manage`) remain on the key.
-- ============================================================================

DO $$
DECLARE
  v_res          jsonb;
  v_scopes       jsonb;
  v_deleg        integer;
  v_acts         text[];
  v_widen_failed boolean := false;
BEGIN
  -- Least-privilege EXECUTE grants preserved across CREATE OR REPLACE.
  PERFORM tests.assert(
    NOT has_function_privilege(
      'anon',
      'public.patch_connected_agent_grant(text,text,text,text,text,text,text,jsonb,jsonb,text,timestamptz,boolean,boolean,boolean,boolean,jsonb,boolean,boolean,jsonb,jsonb,jsonb)',
      'EXECUTE'
    )
    AND NOT has_function_privilege(
      'authenticated',
      'public.patch_connected_agent_grant(text,text,text,text,text,text,text,jsonb,jsonb,text,timestamptz,boolean,boolean,boolean,boolean,jsonb,boolean,boolean,jsonb,jsonb,jsonb)',
      'EXECUTE'
    )
    AND has_function_privilege(
      'service_role',
      'public.patch_connected_agent_grant(text,text,text,text,text,text,text,jsonb,jsonb,text,timestamptz,boolean,boolean,boolean,boolean,jsonb,boolean,boolean,jsonb,jsonb,jsonb)',
      'EXECUTE'
    ),
    '17846: patch_connected_agent_grant keeps service_role-only EXECUTE grant'
  );

  INSERT INTO public.organizations (id, name, graph_name)
  VALUES ('org-17846', 'Org 17846', 'org_17846')
  ON CONFLICT (id) DO NOTHING;

  -- 1. Non-delegated read-only API key (delegation_depth = NULL, scopes = ["graphs:read"])
  --    narrowed to capabilities = [] must stamp delegation_depth = 0 and scopes = [].
  INSERT INTO public.api_keys (
    id, org_id, lookup_hash, key_prefix,
    scopes, delegation_depth, owner_user_id, created_by
  ) VALUES (
    'key-17846-a', 'org-17846', 'lh-17846-a', 'tk_17846a',
    '["graphs:read"]'::jsonb, NULL, 'usr-17846', 'usr-17846'
  );

  v_res := public.patch_connected_agent_grant(
    'agt_17846_a', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-a', 'Read-Only Key',
    '[]'::jsonb, '{"mode":"selected","graphs":{}}'::jsonb, 'active', now(),
    true, true, false, false,
    '["read","write","delete"]'::jsonb, true, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-a';
  v_acts := public._actions_from_api_scopes(v_scopes, v_deleg);
  PERFORM tests.assert(v_res->'capabilities' = '[]'::jsonb, '17846: grant narrowed to []');
  PERFORM tests.assert(v_scopes = '[]'::jsonb, '17846: api_keys.scopes narrowed to []');
  PERFORM tests.assert(v_deleg = 0, '17846: delegation_depth stamped to 0 so (NULL, []) never triggers legacy_full_access');
  PERFORM tests.assert(v_acts = ARRAY[]::text[], '17846: _actions_from_api_scopes returns empty array');

  -- Subsequent PATCH attempting to widen back to read/write/delete must fail.
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17846_a', 'org-17846', 'usr-17846', 'api_key',
      NULL, 'key-17846-a', 'Read-Only Key',
      '["read","write","delete"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', now(),
      true, false, false, false,
      '["read","write","delete"]'::jsonb, true, false, NULL
    );
  EXCEPTION WHEN OTHERS THEN
    v_widen_failed := (SQLERRM LIKE '%api_key_scope_exceeded%');
  END;
  PERFORM tests.assert(v_widen_failed, '17846: follow-up widen after empty-capability narrowing fails api_key_scope_exceeded');

  -- 2. Legacy full-access key (delegation_depth = NULL, scopes = []):
  --    (a) status-only pause preserves legacy (NULL, []);
  --    (b) explicit narrowing to [] stamps delegation_depth = 0 and blocks re-widening.
  INSERT INTO public.api_keys (
    id, org_id, lookup_hash, key_prefix,
    scopes, delegation_depth, owner_user_id, created_by
  ) VALUES (
    'key-17846-b', 'org-17846', 'lh-17846-b', 'tk_17846b',
    '[]'::jsonb, NULL, 'usr-17846', 'usr-17846'
  );

  PERFORM public.patch_connected_agent_grant(
    'agt_17846_b', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-b', 'Legacy Key',
    '["read","write","delete"]'::jsonb, '{"mode":"all"}'::jsonb, 'paused', now(),
    false, false, true, false,
    '["read","write","delete"]'::jsonb, true, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-b';
  PERFORM tests.assert(
    v_scopes = '[]'::jsonb AND v_deleg IS NULL,
    '17846: status-only pause preserves legacy full-access key (NULL, [])'
  );

  PERFORM public.patch_connected_agent_grant(
    'agt_17846_b', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-b', 'Legacy Key',
    '[]'::jsonb, '{"mode":"selected","graphs":{}}'::jsonb, 'active', now(),
    true, true, true, false,
    '["read","write","delete"]'::jsonb, true, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-b';
  PERFORM tests.assert(
    v_scopes = '[]'::jsonb AND v_deleg = 0,
    '17846: narrowing legacy key to [] stamps delegation_depth = 0'
  );

  v_widen_failed := false;
  BEGIN
    PERFORM public.patch_connected_agent_grant(
      'agt_17846_b', 'org-17846', 'usr-17846', 'api_key',
      NULL, 'key-17846-b', 'Legacy Key',
      '["read"]'::jsonb, '{"mode":"all"}'::jsonb, 'active', now(),
      true, false, false, false,
      '["read","write","delete"]'::jsonb, true, false, NULL
    );
  EXCEPTION WHEN OTHERS THEN
    v_widen_failed := (SQLERRM LIKE '%api_key_scope_exceeded%');
  END;
  PERFORM tests.assert(v_widen_failed, '17846: narrowed legacy key cannot be re-widened to read');

  -- 3. Non-delegated key holding an admin extra scope (`keys:manage`):
  --    (a) p_allow_extra_key_scopes = true retains ["keys:manage"] and keeps
  --        delegation_depth = NULL (satisfies chk_minted_key_no_escalation);
  --    (b) p_allow_extra_key_scopes = false strips extra scope -> writes []
  --        and stamps delegation_depth = 0 (satisfies chk_minted_key_no_escalation).
  INSERT INTO public.api_keys (
    id, org_id, lookup_hash, key_prefix,
    scopes, delegation_depth, owner_user_id, created_by
  ) VALUES (
    'key-17846-c', 'org-17846', 'lh-17846-c', 'tk_17846c',
    '["graphs:read","keys:manage"]'::jsonb, NULL, 'usr-17846', 'usr-17846'
  );

  PERFORM public.patch_connected_agent_grant(
    'agt_17846_c', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-c', 'Admin Extra Key',
    '[]'::jsonb, '{"mode":"selected","graphs":{}}'::jsonb, 'active', now(),
    true, true, false, false,
    '["read","write","delete"]'::jsonb, true, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-c';
  PERFORM tests.assert(
    v_scopes = '["keys:manage"]'::jsonb AND v_deleg IS NULL,
    '17846: retained extra scope keeps delegation_depth NULL without violating chk_minted_key_no_escalation'
  );
  PERFORM tests.assert(
    public._actions_from_api_scopes(v_scopes, v_deleg) = ARRAY[]::text[],
    '17846: extra-only scopes yield zero data actions'
  );

  -- Now strip extra scope under p_allow_extra_key_scopes = false (status-only PATCH).
  PERFORM public.patch_connected_agent_grant(
    'agt_17846_c', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-c', 'Admin Extra Key',
    '[]'::jsonb, '{"mode":"selected","graphs":{}}'::jsonb, 'paused', now(),
    false, false, true, false,
    '["read","write","delete"]'::jsonb, false, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-c';
  PERFORM tests.assert(
    v_scopes = '[]'::jsonb AND v_deleg = 0,
    '17846: stripping last extra scope stamps delegation_depth = 0 instead of flipping legacy'
  );

  -- 4. Status-only PATCH when user role lost all data actions clamps a
  --    non-delegated read-only key to (delegation_depth = 0, scopes = []).
  INSERT INTO public.api_keys (
    id, org_id, lookup_hash, key_prefix,
    scopes, delegation_depth, owner_user_id, created_by
  ) VALUES (
    'key-17846-d', 'org-17846', 'lh-17846-d', 'tk_17846d',
    '["graphs:read"]'::jsonb, NULL, 'usr-17846', 'usr-17846'
  );
  PERFORM public.patch_connected_agent_grant(
    'agt_17846_d', 'org-17846', 'usr-17846', 'api_key',
    NULL, 'key-17846-d', 'Clamped Key',
    NULL, '{"mode":"all"}'::jsonb, 'paused', now(),
    false, false, true, false,
    '[]'::jsonb, true, false, NULL
  );
  SELECT scopes, delegation_depth INTO v_scopes, v_deleg
    FROM public.api_keys WHERE id = 'key-17846-d';
  PERFORM tests.assert(
    v_scopes = '[]'::jsonb AND v_deleg = 0,
    '17846: omitted-capabilities clamp to empty stamps delegation_depth = 0'
  );
END $$;
