-- ============================================================================
-- Migration 20270102005000: Keep narrowed empty-scope API keys non-legacy (#17846)
-- ----------------------------------------------------------------------------
-- Follow-up to 20261229040000_connected_agent_rpcs.sql (#17666 / #17670).
--
-- In Tortoise's API key model (`20260901000001_graphs_and_key_scopes.sql`),
-- `(delegation_depth IS NULL, scopes = '[]'::jsonb)` is the sentinel for a
-- `legacy_full_access` key (`read`, `write`, `delete`), whereas
-- `(delegation_depth = 0, scopes = '[]'::jsonb)` is a zero-capability no-op
-- key.
--
-- Previously, when `public.patch_connected_agent_grant` narrowed a
-- non-delegated personal API key (`delegation_depth IS NULL`, e.g.
-- `scopes = ["graphs:read"]` or a legacy full-access key) down to zero
-- capabilities (`[]`) with no retained non-data extra scopes, it wrote (or
-- left) `api_keys.scopes = '[]'::jsonb` while leaving
-- `api_keys.delegation_depth = NULL`. Subsequent `_actions_from_api_scopes` /
-- `compute_api_key_ceiling` / `resolve_api_key` reads then misclassified the
-- narrowed key as `legacy_full_access`, allowing a follow-up PATCH to widen a
-- formerly read-only (or zeroed) key to `read` + `write` + `delete`.
--
-- This migration updates `public.patch_connected_agent_grant` in place
-- (identical signature, SECURITY DEFINER, `SET search_path = ''`, and
-- `service_role`-only EXECUTE grants) to stamp `delegation_depth = 0` whenever
-- a non-delegated key transitions through the narrowing branch to an empty
-- `v_new_key_scopes = '[]'::jsonb` array:
--   - Satisfies `chk_minted_key_no_escalation` because `v_new_key_scopes` is
--     strictly `'[]'::jsonb` (contains zero escalation scopes).
--   - Leaves `delegation_depth IS NULL` untouched when non-data extra scopes
--     (e.g. `keys:manage`) are preserved, because `v_new_key_scopes` is
--     non-empty and therefore never misclassified as `legacy_full_access`.
--   - Preserves `legacy_full_access` on non-narrowing edits (such as
--     status-only pause/resume on a legacy full-access key).
--
-- Reversible rollback: re-apply `patch_connected_agent_grant` from
-- `20261229040000_connected_agent_rpcs.sql`.
-- ============================================================================

CREATE OR REPLACE FUNCTION public.patch_connected_agent_grant(
    p_agent_id               text,
    p_org_id                 text,
    p_user_id                text,
    p_credential_kind        text,
    p_client_id              text,
    p_key_id                 text,
    p_label                  text,
    p_capabilities           jsonb,
    p_graph_scope            jsonb,
    p_status                 text,
    p_now                    timestamptz,
    p_update_capabilities    boolean DEFAULT true,
    p_update_graph_scope     boolean DEFAULT true,
    p_update_status          boolean DEFAULT true,
    p_clamp_explicit_scope   boolean DEFAULT false,
    p_user_actions           jsonb   DEFAULT '["read","write","delete","share_internal","share_external"]'::jsonb,
    p_allow_extra_key_scopes boolean DEFAULT true,
    p_revoke_credential      boolean DEFAULT false,
    p_audit_event            jsonb   DEFAULT NULL,
    p_required_graph_actions jsonb   DEFAULT NULL,
    p_initial_graph_scope    jsonb   DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_order                text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_data_api_scopes      text[] := ARRAY['graphs:read', 'graphs:write', 'graphs:delete_content', 'graphs:share_internal', 'graphs:share_external'];
    v_existing             record;
    v_has_existing         boolean := false;
    v_grant                record;
    v_key                  record;
    v_has_key              boolean := false;
    v_user_acts            text[];
    v_req_caps             text[];
    v_key_acts             text[];
    v_base_caps            text[];
    v_final_caps           text[];
    v_initial_scope        jsonb;
    v_final_scope          jsonb;
    v_final_status         text;
    v_before_snapshot      jsonb;
    v_cur_scopes           jsonb;
    v_raw_extras           jsonb;
    v_kept_extras          jsonb;
    v_was_legacy           boolean;
    v_new_key_scopes       jsonb;
    v_new_delegation_depth integer;
    v_rt_ids               text[] := ARRAY[]::text[];
    v_rt_scopes            text[] := ARRAY[]::text[];
    v_at_ids               text[] := ARRAY[]::text[];
    v_at_scopes            text[] := ARRAY[]::text[];
    v_live_union           text[] := ARRAY[]::text[];
    v_has_live_tokens      boolean := false;
    v_tok                  record;
    v_tok_caps             text[];
    v_target_caps          text[];
    v_keep_offline         boolean;
    v_new_tok_scope        text;
    v_i                    integer;
    v_gid                  text;
    v_g_acts_json          jsonb;
    v_g_act                text;
    v_audit_detail         jsonb;
    v_audit_persisted      boolean := false;
BEGIN
    IF p_credential_kind NOT IN ('oauth', 'api_key') THEN
        RAISE EXCEPTION 'invalid credential_kind: %', p_credential_kind;
    END IF;
    IF p_status NOT IN ('active', 'paused', 'revoked') THEN
        RAISE EXCEPTION 'invalid grant status: %', p_status;
    END IF;

    -- 1. Serialize per-agent mutations even before an agent_grants row exists.
    --    For OAuth agents, ALSO acquire the shared `_oauth_agent_xact_lock`
    --    before taking any row lock so concurrent `rotate_oauth_refresh` /
    --    `redeem_oauth_code` calls cannot slip phantom rows past our scan.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_agent_id, 0));
    IF p_credential_kind = 'oauth' THEN
        PERFORM public._oauth_agent_xact_lock(p_org_id, p_user_id, p_client_id);
    END IF;

    -- Pre-edit scope fallback when inserting the first agent_grants row.
    v_initial_scope := COALESCE(
        p_initial_graph_scope,
        CASE
            WHEN p_update_graph_scope AND NOT p_revoke_credential THEN '{"mode":"all"}'::jsonb
            ELSE COALESCE(p_graph_scope, '{"mode":"all"}'::jsonb)
        END
    );

    -- 2. Lock existing agent_grants row (if any).
    SELECT agent_id, org_id, user_id, credential_kind,
           client_id, key_id, label,
           capabilities, graph_scope, status,
           created_at, updated_at, last_used_at, revoked_at
      INTO v_existing
      FROM public.agent_grants
     WHERE agent_id = p_agent_id
       FOR UPDATE;
    v_has_existing := FOUND;

    IF v_has_existing AND v_existing.status = 'revoked' THEN
        IF p_revoke_credential THEN
            -- Idempotent DELETE retry / concurrent DELETE loser: no mutation,
            -- no duplicate audit event.
            RETURN jsonb_build_object(
                'agent_id',        v_existing.agent_id,
                'org_id',          v_existing.org_id,
                'user_id',         v_existing.user_id,
                'credential_kind', v_existing.credential_kind,
                'client_id',       v_existing.client_id,
                'key_id',          v_existing.key_id,
                'label',           v_existing.label,
                'capabilities',    v_existing.capabilities,
                'graph_scope',     v_existing.graph_scope,
                'status',          v_existing.status,
                'created_at',      v_existing.created_at,
                'updated_at',      v_existing.updated_at,
                'last_used_at',    v_existing.last_used_at,
                'revoked_at',      v_existing.revoked_at,
                'already_revoked', true,
                'audit_persisted', false,
                'before',          jsonb_build_object(
                    'capabilities', v_existing.capabilities,
                    'graph_scope',  v_existing.graph_scope,
                    'status',       v_existing.status
                )
            );
        END IF;
        RAISE EXCEPTION 'agent_grant_revoked: %', p_agent_id;
    END IF;

    -- 3. Revocation path (DELETE /v1/me/agents/{agent_id}): lock & revoke
    --    credentials, mark grant revoked, and persist audit_events atomically.
    IF p_revoke_credential THEN
        IF p_credential_kind = 'api_key' THEN
            UPDATE public.api_keys
               SET revoked_at = p_now
             WHERE id = p_key_id
               AND org_id = p_org_id
               AND revoked_at IS NULL;
        ELSE
            -- Lock order matches rotate_oauth_refresh: refresh -> access.
            UPDATE public.oauth_refresh_tokens
               SET revoked_at = p_now
             WHERE user_id = p_user_id
               AND org_id = p_org_id
               AND client_id = p_client_id
               AND revoked_at IS NULL;
            UPDATE public.oauth_access_tokens
               SET revoked_at = p_now
             WHERE user_id = p_user_id
               AND org_id = p_org_id
               AND client_id = p_client_id
               AND revoked_at IS NULL;
        END IF;

        IF v_has_existing THEN
            v_before_snapshot := jsonb_build_object(
                'capabilities', v_existing.capabilities,
                'graph_scope',  v_existing.graph_scope,
                'status',       v_existing.status
            );
            UPDATE public.agent_grants
               SET status     = 'revoked',
                   updated_at = p_now,
                   revoked_at = p_now
             WHERE agent_id = p_agent_id
            RETURNING agent_id, org_id, user_id, credential_kind,
                      client_id, key_id, label,
                      capabilities, graph_scope, status,
                      created_at, updated_at, last_used_at, revoked_at
              INTO v_grant;
        ELSE
            v_req_caps := public._normalize_agent_actions(p_capabilities);
            v_before_snapshot := jsonb_build_object(
                'capabilities', to_jsonb(v_req_caps),
                'graph_scope',  v_initial_scope,
                'status',       'active'
            );
            INSERT INTO public.agent_grants (
                agent_id, org_id, user_id, credential_kind,
                client_id, key_id, label,
                capabilities, graph_scope, status,
                created_at, updated_at, last_used_at, revoked_at
            ) VALUES (
                p_agent_id, p_org_id, p_user_id, p_credential_kind,
                p_client_id, p_key_id, COALESCE(p_label, ''),
                to_jsonb(v_req_caps),
                v_initial_scope,
                'revoked',
                p_now, p_now, NULL, p_now
            )
            RETURNING agent_id, org_id, user_id, credential_kind,
                      client_id, key_id, label,
                      capabilities, graph_scope, status,
                      created_at, updated_at, last_used_at, revoked_at
              INTO v_grant;
        END IF;

        IF p_audit_event IS NOT NULL AND jsonb_typeof(p_audit_event) = 'object' THEN
            v_audit_detail := COALESCE(p_audit_event->'detail', '{}'::jsonb)
                || jsonb_build_object(
                    'capabilities', v_grant.capabilities,
                    'graph_scope',  v_grant.graph_scope
                );
            INSERT INTO public.audit_events (
                id, org_id, actor_user_id, operation,
                resource_type, resource_id, ip_address,
                user_agent, detail, created_at
            ) VALUES (
                p_audit_event->>'id',
                p_org_id,
                p_audit_event->>'actor_user_id',
                p_audit_event->>'operation',
                p_audit_event->>'resource_type',
                p_audit_event->>'resource_id',
                p_audit_event->>'ip_address',
                p_audit_event->>'user_agent',
                v_audit_detail,
                p_now
            )
            ON CONFLICT (id) DO NOTHING;
            v_audit_persisted := true;
        END IF;

        RETURN jsonb_build_object(
            'agent_id',        v_grant.agent_id,
            'org_id',          v_grant.org_id,
            'user_id',         v_grant.user_id,
            'credential_kind', v_grant.credential_kind,
            'client_id',       v_grant.client_id,
            'key_id',          v_grant.key_id,
            'label',           v_grant.label,
            'capabilities',    v_grant.capabilities,
            'graph_scope',     v_grant.graph_scope,
            'status',          v_grant.status,
            'created_at',      v_grant.created_at,
            'updated_at',      v_grant.updated_at,
            'last_used_at',    v_grant.last_used_at,
            'revoked_at',      v_grant.revoked_at,
            'already_revoked', false,
            'audit_persisted', v_audit_persisted,
            'before',          v_before_snapshot
        );
    END IF;

    -- 4. PATCH path: lock credentials, validate against LOCKED state, clamp
    --    omitted fields against LOCKED rows, and commit grant + credentials +
    --    audit atomically in ONE transaction.
    v_user_acts := public._normalize_agent_actions(p_user_actions);
    v_req_caps  := public._normalize_agent_actions(p_capabilities);

    IF p_credential_kind = 'api_key' THEN
        SELECT id, scopes, delegation_depth, revoked_at
          INTO v_key
          FROM public.api_keys
         WHERE id = p_key_id
           AND org_id = p_org_id
           FOR UPDATE;
        v_has_key := FOUND;
        IF NOT v_has_key OR v_key.revoked_at IS NOT NULL THEN
            RAISE EXCEPTION 'api_keys PATCH matched 0 active rows for %', p_key_id;
        END IF;

        v_key_acts := public._actions_from_api_scopes(v_key.scopes, v_key.delegation_depth);

        IF v_has_existing THEN
            v_before_snapshot := jsonb_build_object(
                'capabilities', v_existing.capabilities,
                'graph_scope',  v_existing.graph_scope,
                'status',       v_existing.status
            );
            v_base_caps := public._normalize_agent_actions(v_existing.capabilities);
        ELSE
            v_base_caps := v_key_acts;
            v_before_snapshot := jsonb_build_object(
                'capabilities', to_jsonb(v_base_caps),
                'graph_scope',  v_initial_scope,
                'status',       'active'
            );
        END IF;

        IF p_update_capabilities THEN
            IF NOT (v_req_caps <@ v_user_acts) THEN
                RAISE EXCEPTION 'user_capabilities_exceeded: %', p_agent_id;
            END IF;
            IF NOT (v_req_caps <@ v_key_acts) THEN
                RAISE EXCEPTION 'api_key_scope_exceeded: %', p_agent_id;
            END IF;
            v_final_caps := v_req_caps;
        ELSE
            SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
              INTO v_final_caps
              FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
             WHERE a = ANY(v_base_caps)
               AND a = ANY(v_user_acts)
               AND a = ANY(v_key_acts);
            IF 'write' = ANY(v_final_caps) AND NOT ('read' = ANY(v_final_caps)) THEN
                v_final_caps := array_remove(v_final_caps, 'write');
            END IF;
        END IF;

        v_cur_scopes := CASE
            WHEN v_key.scopes IS NOT NULL AND jsonb_typeof(v_key.scopes) = 'array'
            THEN v_key.scopes
            ELSE '[]'::jsonb
        END;
        v_was_legacy := (v_key.delegation_depth IS NULL) AND (jsonb_array_length(v_cur_scopes) = 0);
        SELECT COALESCE(jsonb_agg(elem), '[]'::jsonb)
          INTO v_raw_extras
          FROM jsonb_array_elements_text(v_cur_scopes) AS elem
         WHERE elem <> '' AND NOT (elem = ANY(v_data_api_scopes));
        v_kept_extras := CASE WHEN p_allow_extra_key_scopes THEN v_raw_extras ELSE '[]'::jsonb END;

        v_new_delegation_depth := v_key.delegation_depth;
        IF (NOT p_update_capabilities)
           AND (v_final_caps <@ v_key_acts AND v_key_acts <@ v_final_caps)
           AND v_kept_extras = v_raw_extras THEN
            v_new_key_scopes := v_cur_scopes;
        ELSIF v_was_legacy
              AND v_final_caps = ARRAY['read', 'write', 'delete']
              AND jsonb_array_length(v_kept_extras) = 0 THEN
            v_new_key_scopes := '[]'::jsonb;
        ELSE
            v_new_key_scopes := public._api_scopes_for_actions(v_final_caps) || v_kept_extras;
            -- #17846: Narrowing a non-delegated key (`delegation_depth IS NULL`)
            -- down to zero scopes (`[]`) must stamp `delegation_depth = 0` so
            -- `(NULL, [])` never reclassifies the key as `legacy_full_access`.
            IF v_new_delegation_depth IS NULL
               AND jsonb_array_length(v_new_key_scopes) = 0 THEN
                v_new_delegation_depth := 0;
            END IF;
        END IF;

        IF v_new_key_scopes IS DISTINCT FROM v_cur_scopes
           OR v_new_delegation_depth IS DISTINCT FROM v_key.delegation_depth THEN
            UPDATE public.api_keys
               SET scopes           = v_new_key_scopes,
                   delegation_depth = v_new_delegation_depth
             WHERE id = p_key_id
               AND org_id = p_org_id
               AND revoked_at IS NULL;
        END IF;
    ELSE
        -- OAuth: lock live refresh tokens first, then live access tokens
        -- (ORDER BY id FOR UPDATE), serialized with rotate/redeem via
        -- `_oauth_agent_xact_lock`.
        FOR v_tok IN
            SELECT id, scope
              FROM public.oauth_refresh_tokens
             WHERE user_id = p_user_id
               AND org_id = p_org_id
               AND client_id = p_client_id
               AND revoked_at IS NULL
               AND (expires_at IS NULL OR expires_at > p_now)
             ORDER BY id
               FOR UPDATE
        LOOP
            v_has_live_tokens := true;
            v_rt_ids := array_append(v_rt_ids, v_tok.id);
            v_rt_scopes := array_append(v_rt_scopes, COALESCE(v_tok.scope, ''));
            v_live_union := v_live_union || public._actions_from_oauth_scope(v_tok.scope);
        END LOOP;

        FOR v_tok IN
            SELECT id, scope
              FROM public.oauth_access_tokens
             WHERE user_id = p_user_id
               AND org_id = p_org_id
               AND client_id = p_client_id
               AND revoked_at IS NULL
               AND (expires_at IS NULL OR expires_at > p_now)
             ORDER BY id
               FOR UPDATE
        LOOP
            v_has_live_tokens := true;
            v_at_ids := array_append(v_at_ids, v_tok.id);
            v_at_scopes := array_append(v_at_scopes, COALESCE(v_tok.scope, ''));
            v_live_union := v_live_union || public._actions_from_oauth_scope(v_tok.scope);
        END LOOP;

        SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
          INTO v_live_union
          FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
         WHERE a = ANY(v_live_union);

        IF v_has_existing THEN
            v_before_snapshot := jsonb_build_object(
                'capabilities', v_existing.capabilities,
                'graph_scope',  v_existing.graph_scope,
                'status',       v_existing.status
            );
            v_base_caps := public._normalize_agent_actions(v_existing.capabilities);
        ELSE
            v_base_caps := CASE WHEN v_has_live_tokens THEN v_live_union ELSE v_req_caps END;
            v_before_snapshot := jsonb_build_object(
                'capabilities', to_jsonb(v_base_caps),
                'graph_scope',  v_initial_scope,
                'status',       'active'
            );
        END IF;

        IF p_update_capabilities THEN
            IF NOT (v_req_caps <@ v_user_acts) THEN
                RAISE EXCEPTION 'user_capabilities_exceeded: %', p_agent_id;
            END IF;
            v_final_caps := v_req_caps;
        ELSE
            SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
              INTO v_final_caps
              FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
             WHERE a = ANY(v_base_caps)
               AND a = ANY(v_user_acts)
               AND (NOT v_has_live_tokens OR a = ANY(v_live_union));
            IF 'write' = ANY(v_final_caps) AND NOT ('read' = ANY(v_final_caps)) THEN
                v_final_caps := array_remove(v_final_caps, 'write');
            END IF;
        END IF;

        -- Reconcile every locked live refresh token against v_final_caps.
        IF array_length(v_rt_ids, 1) IS NOT NULL THEN
            FOR v_i IN 1 .. array_length(v_rt_ids, 1) LOOP
                v_tok_caps := public._actions_from_oauth_scope(v_rt_scopes[v_i]);
                IF p_update_capabilities THEN
                    v_target_caps := v_final_caps;
                ELSE
                    SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
                      INTO v_target_caps
                      FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
                     WHERE a = ANY(v_tok_caps) AND a = ANY(v_final_caps);
                    IF 'write' = ANY(v_target_caps) AND NOT ('read' = ANY(v_target_caps)) THEN
                        v_target_caps := array_remove(v_target_caps, 'write');
                    END IF;
                    IF v_target_caps = v_tok_caps THEN
                        CONTINUE;
                    END IF;
                END IF;
                v_keep_offline := 'offline_access' = ANY(
                    regexp_split_to_array(btrim(v_rt_scopes[v_i]), '\s+'));
                v_new_tok_scope := public._oauth_scope_for_actions(v_target_caps, v_keep_offline);
                IF v_new_tok_scope IS DISTINCT FROM v_rt_scopes[v_i] THEN
                    UPDATE public.oauth_refresh_tokens
                       SET scope = v_new_tok_scope
                     WHERE id = v_rt_ids[v_i]
                       AND user_id = p_user_id
                       AND org_id = p_org_id;
                END IF;
            END LOOP;
        END IF;

        -- Reconcile every locked live access token against v_final_caps.
        IF array_length(v_at_ids, 1) IS NOT NULL THEN
            FOR v_i IN 1 .. array_length(v_at_ids, 1) LOOP
                v_tok_caps := public._actions_from_oauth_scope(v_at_scopes[v_i]);
                IF p_update_capabilities THEN
                    v_target_caps := v_final_caps;
                ELSE
                    SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
                      INTO v_target_caps
                      FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
                     WHERE a = ANY(v_tok_caps) AND a = ANY(v_final_caps);
                    IF 'write' = ANY(v_target_caps) AND NOT ('read' = ANY(v_target_caps)) THEN
                        v_target_caps := array_remove(v_target_caps, 'write');
                    END IF;
                    IF v_target_caps = v_tok_caps THEN
                        CONTINUE;
                    END IF;
                END IF;
                v_keep_offline := 'offline_access' = ANY(
                    regexp_split_to_array(btrim(v_at_scopes[v_i]), '\s+'));
                v_new_tok_scope := public._oauth_scope_for_actions(v_target_caps, v_keep_offline);
                IF v_new_tok_scope IS DISTINCT FROM v_at_scopes[v_i] THEN
                    UPDATE public.oauth_access_tokens
                       SET scope = v_new_tok_scope
                     WHERE id = v_at_ids[v_i]
                       AND user_id = p_user_id
                       AND org_id = p_org_id;
                END IF;
            END LOOP;
        END IF;
    END IF;

    -- 5. Resolve graph_scope against the LOCKED row and v_final_caps so
    --    omitted-field edits never overwrite concurrent graph selections and
    --    stale explicit graph edits (even when collapsed to mode='all') fail
    --    closed against concurrently narrowed capabilities.
    IF p_update_graph_scope THEN
        v_final_scope := COALESCE(p_graph_scope, '{"mode":"all"}'::jsonb);
        IF (NOT p_update_capabilities) AND (NOT p_clamp_explicit_scope) THEN
            IF p_required_graph_actions IS NOT NULL
               AND jsonb_typeof(p_required_graph_actions) = 'array' THEN
                FOR v_g_act IN SELECT jsonb_array_elements_text(p_required_graph_actions) LOOP
                    IF NOT (v_g_act = ANY(v_final_caps)) THEN
                        RAISE EXCEPTION 'graph_actions_exceed_capabilities: %', p_agent_id;
                    END IF;
                END LOOP;
            END IF;
            IF COALESCE(v_final_scope->>'mode', 'all') = 'selected' THEN
                FOR v_gid, v_g_acts_json IN
                    SELECT key, value
                      FROM jsonb_each(COALESCE(v_final_scope->'graphs', '{}'::jsonb))
                LOOP
                    IF jsonb_typeof(v_g_acts_json) = 'array' THEN
                        FOR v_g_act IN SELECT jsonb_array_elements_text(v_g_acts_json) LOOP
                            IF NOT (v_g_act = ANY(v_final_caps)) THEN
                                RAISE EXCEPTION 'graph_actions_exceed_capabilities: %', p_agent_id;
                            END IF;
                        END LOOP;
                    END IF;
                END LOOP;
            END IF;
        END IF;
        v_final_scope := public._clamp_graph_scope_to_caps(v_final_scope, v_final_caps);
    ELSIF v_has_existing THEN
        v_final_scope := public._clamp_graph_scope_to_caps(v_existing.graph_scope, v_final_caps);
    ELSE
        v_final_scope := public._clamp_graph_scope_to_caps(v_initial_scope, v_final_caps);
    END IF;

    -- 6. Resolve status and persist agent_grants preserving label/last_used_at.
    IF p_update_status THEN
        v_final_status := p_status;
    ELSIF v_has_existing THEN
        v_final_status := v_existing.status;
    ELSE
        v_final_status := p_status;
    END IF;

    IF v_has_existing THEN
        UPDATE public.agent_grants
           SET capabilities = to_jsonb(v_final_caps),
               graph_scope  = v_final_scope,
               status       = v_final_status,
               updated_at   = p_now,
               revoked_at   = CASE
                   WHEN p_update_status AND v_final_status = 'revoked' THEN p_now
                   WHEN p_update_status THEN NULL
                   ELSE public.agent_grants.revoked_at
               END
         WHERE agent_id = p_agent_id
        RETURNING agent_id, org_id, user_id, credential_kind,
                  client_id, key_id, label,
                  capabilities, graph_scope, status,
                  created_at, updated_at, last_used_at, revoked_at
          INTO v_grant;
    ELSE
        INSERT INTO public.agent_grants (
            agent_id, org_id, user_id, credential_kind,
            client_id, key_id, label,
            capabilities, graph_scope, status,
            created_at, updated_at, last_used_at, revoked_at
        ) VALUES (
            p_agent_id, p_org_id, p_user_id, p_credential_kind,
            p_client_id, p_key_id, COALESCE(p_label, ''),
            to_jsonb(v_final_caps), v_final_scope, v_final_status,
            p_now, p_now, NULL,
            CASE WHEN v_final_status = 'revoked' THEN p_now ELSE NULL END
        )
        RETURNING agent_id, org_id, user_id, credential_kind,
                  client_id, key_id, label,
                  capabilities, graph_scope, status,
                  created_at, updated_at, last_used_at, revoked_at
          INTO v_grant;
    END IF;

    -- 7. Persist audit_events atomically in the SAME transaction.
    IF p_audit_event IS NOT NULL AND jsonb_typeof(p_audit_event) = 'object' THEN
        v_audit_detail := COALESCE(p_audit_event->'detail', '{}'::jsonb)
            || jsonb_build_object(
                'before', v_before_snapshot,
                'after',  jsonb_build_object(
                    'capabilities', v_grant.capabilities,
                    'graph_scope',  v_grant.graph_scope,
                    'status',       v_grant.status
                )
            );
        INSERT INTO public.audit_events (
            id, org_id, actor_user_id, operation,
            resource_type, resource_id, ip_address,
            user_agent, detail, created_at
        ) VALUES (
            p_audit_event->>'id',
            p_org_id,
            p_audit_event->>'actor_user_id',
            p_audit_event->>'operation',
            p_audit_event->>'resource_type',
            p_audit_event->>'resource_id',
            p_audit_event->>'ip_address',
            p_audit_event->>'user_agent',
            v_audit_detail,
            p_now
        )
        ON CONFLICT (id) DO NOTHING;
        v_audit_persisted := true;
    END IF;

    RETURN jsonb_build_object(
        'agent_id',        v_grant.agent_id,
        'org_id',          v_grant.org_id,
        'user_id',         v_grant.user_id,
        'credential_kind', v_grant.credential_kind,
        'client_id',       v_grant.client_id,
        'key_id',          v_grant.key_id,
        'label',           v_grant.label,
        'capabilities',    v_grant.capabilities,
        'graph_scope',     v_grant.graph_scope,
        'status',          v_grant.status,
        'created_at',      v_grant.created_at,
        'updated_at',      v_grant.updated_at,
        'last_used_at',    v_grant.last_used_at,
        'revoked_at',      v_grant.revoked_at,
        'already_revoked', false,
        'audit_persisted', v_audit_persisted,
        'before',          v_before_snapshot
    );
END;
$$;

REVOKE ALL ON FUNCTION public.patch_connected_agent_grant(
    text, text, text, text, text, text, text, jsonb, jsonb, text,
    timestamptz, boolean, boolean, boolean, boolean, jsonb, boolean,
    boolean, jsonb, jsonb, jsonb
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.patch_connected_agent_grant(
    text, text, text, text, text, text, text, jsonb, jsonb, text,
    timestamptz, boolean, boolean, boolean, boolean, jsonb, boolean,
    boolean, jsonb, jsonb, jsonb
) TO service_role;
