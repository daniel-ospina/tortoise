-- ============================================================================
-- Migration 20261229040000: Atomic connected-agent RPCs (#17666, #17583)
-- ----------------------------------------------------------------------------
-- Replaces multi-request REST mutations on connected agents with ONE Postgres
-- transaction (matching 20261013000002's OAuth mint RPC architecture) and
-- moves bulk OAuth client metadata lookup off GET query strings into a POST
-- JSON body so arbitrarily long CIMD URLs never trip URL length limits.
--
--   1. `public._oauth_agent_xact_lock` — deterministic transaction-scoped
--      advisory lock keyed on `(org_id, user_id, client_id)` shared by
--      `patch_connected_agent_grant` (OAuth arm), `rotate_oauth_refresh`, and
--      `redeem_oauth_code` so concurrent OAuth rotation/minting and permission
--      PATCH/DELETE serialize cleanly under READ COMMITTED without phantom-row
--      misses, lost permission updates, or zombie tokens.
--   2. `public.patch_connected_agent_grant` — serializes per-agent mutations
--      with `pg_advisory_xact_lock` (and `_oauth_agent_xact_lock` for OAuth),
--      locks `public.agent_grants` (`FOR UPDATE`) and the underlying credential
--      rows (`public.api_keys` OR `public.oauth_refresh_tokens` ->
--      `public.oauth_access_tokens`, matching `rotate_oauth_refresh` lock
--      order), validates/clamps capabilities and graph/space scopes against the
--      LOCKED rows inside the transaction (including `p_required_graph_actions`
--      for explicit matrices collapsed to `mode='all'` and accurate
--      `p_initial_graph_scope` before-snapshots on first-ever edits), updates
--      grants + credentials atomically, and persists the corresponding
--      `public.audit_events` row in the SAME transaction.
--   3. `public.rotate_oauth_refresh` & `public.redeem_oauth_code` — updated
--      in-place via CREATE OR REPLACE to acquire `_oauth_agent_xact_lock`
--      BEFORE taking any row lock (preserving identical signatures, return
--      shapes, and service_role-only EXECUTE grants from 20261013000002).
--   4. `public.get_oauth_clients_by_ids` — STABLE read-only lookup accepting
--      `text[]` in the POST body and returning non-revoked public client
--      metadata (never `client_secret_hash`).
--
-- SECURITY DEFINER + `SET search_path = ''` with fully-qualified table names,
-- and service_role-only EXECUTE (anon/authenticated revoked on every function).
--
-- Reversible rollback:
--   DROP FUNCTION IF EXISTS public.get_oauth_clients_by_ids(text[]);
--   DROP FUNCTION IF EXISTS public.patch_connected_agent_grant(
--       text, text, text, text, text, text, text, jsonb, jsonb, text,
--       timestamptz, boolean, boolean, boolean, boolean, jsonb, boolean,
--       boolean, jsonb, jsonb, jsonb);
--   -- Re-apply 20261013000002_oauth_mint_rpcs.sql before dropping the shared
--   -- advisory-lock helper so rotate_oauth_refresh/redeem_oauth_code revert.
--   DROP FUNCTION IF EXISTS public._oauth_agent_xact_lock(text, text, text);
--   DROP FUNCTION IF EXISTS public._clamp_graph_scope_to_caps(jsonb, text[]);
--   DROP FUNCTION IF EXISTS public._oauth_scope_for_actions(text[], boolean);
--   DROP FUNCTION IF EXISTS public._actions_from_oauth_scope(text);
--   DROP FUNCTION IF EXISTS public._api_scopes_for_actions(text[]);
--   DROP FUNCTION IF EXISTS public._actions_from_api_scopes(jsonb, integer);
--   DROP FUNCTION IF EXISTS public._normalize_agent_actions(jsonb);
-- ============================================================================

CREATE OR REPLACE FUNCTION public._oauth_agent_xact_lock(
    p_org_id    text,
    p_user_id   text,
    p_client_id text
)
RETURNS void
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtextextended(
            'oauth_agent|' || COALESCE(p_org_id, '') || '|'
            || COALESCE(p_user_id, '') || '|'
            || COALESCE(p_client_id, ''),
            0
        )
    );
END;
$$;

CREATE OR REPLACE FUNCTION public._normalize_agent_actions(p_actions jsonb)
RETURNS text[]
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_raw   text[] := ARRAY[]::text[];
    v_out   text[];
BEGIN
    IF p_actions IS NULL OR jsonb_typeof(p_actions) <> 'array' THEN
        RETURN ARRAY[]::text[];
    END IF;
    SELECT COALESCE(array_agg(DISTINCT elem), ARRAY[]::text[])
      INTO v_raw
      FROM jsonb_array_elements_text(p_actions) AS elem
     WHERE elem = ANY(v_order);
    IF 'write' = ANY(v_raw) AND NOT ('read' = ANY(v_raw)) THEN
        v_raw := array_append(v_raw, 'read');
    END IF;
    SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
      INTO v_out
      FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
     WHERE a = ANY(v_raw);
    RETURN v_out;
END;
$$;

CREATE OR REPLACE FUNCTION public._actions_from_api_scopes(
    p_scopes           jsonb,
    p_delegation_depth integer
)
RETURNS text[]
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_raw   text[] := ARRAY[]::text[];
    v_tok   text;
    v_out   text[];
BEGIN
    IF p_delegation_depth IS NULL
       AND (p_scopes IS NULL OR jsonb_typeof(p_scopes) <> 'array' OR jsonb_array_length(p_scopes) = 0) THEN
        RETURN ARRAY['read', 'write', 'delete'];
    END IF;
    IF p_scopes IS NULL OR jsonb_typeof(p_scopes) <> 'array' OR jsonb_array_length(p_scopes) = 0 THEN
        RETURN ARRAY[]::text[];
    END IF;
    FOR v_tok IN SELECT jsonb_array_elements_text(p_scopes) LOOP
        IF v_tok = 'graphs:read' THEN
            v_raw := array_append(v_raw, 'read');
        ELSIF v_tok = 'graphs:write' THEN
            v_raw := v_raw || ARRAY['read', 'write', 'delete'];
        ELSIF v_tok = 'graphs:delete_content' THEN
            v_raw := array_append(v_raw, 'delete');
        ELSIF v_tok = 'graphs:share_internal' THEN
            v_raw := array_append(v_raw, 'share_internal');
        ELSIF v_tok = 'graphs:share_external' THEN
            v_raw := array_append(v_raw, 'share_external');
        END IF;
    END LOOP;
    IF 'write' = ANY(v_raw) AND NOT ('read' = ANY(v_raw)) THEN
        v_raw := array_append(v_raw, 'read');
    END IF;
    SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
      INTO v_out
      FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
     WHERE a = ANY(v_raw);
    RETURN v_out;
END;
$$;

CREATE OR REPLACE FUNCTION public._api_scopes_for_actions(p_actions text[])
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order  text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_norm   text[] := COALESCE(p_actions, ARRAY[]::text[]);
    v_scopes jsonb  := '[]'::jsonb;
    v_act    text;
BEGIN
    IF 'write' = ANY(v_norm) AND NOT ('read' = ANY(v_norm)) THEN
        v_norm := array_append(v_norm, 'read');
    END IF;
    FOREACH v_act IN ARRAY v_order LOOP
        IF v_act = ANY(v_norm) THEN
            IF v_act = 'read' THEN
                v_scopes := v_scopes || '["graphs:read"]'::jsonb;
            ELSIF v_act = 'write' THEN
                v_scopes := v_scopes || '["graphs:write"]'::jsonb;
            ELSIF v_act = 'delete' THEN
                v_scopes := v_scopes || '["graphs:delete_content"]'::jsonb;
            ELSIF v_act = 'share_internal' THEN
                v_scopes := v_scopes || '["graphs:share_internal"]'::jsonb;
            ELSIF v_act = 'share_external' THEN
                v_scopes := v_scopes || '["graphs:share_external"]'::jsonb;
            END IF;
        END IF;
    END LOOP;
    RETURN v_scopes;
END;
$$;

CREATE OR REPLACE FUNCTION public._actions_from_oauth_scope(p_scope text)
RETURNS text[]
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order        text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_tokens       text[];
    v_tok          text;
    v_granular     text[] := ARRAY[]::text[];
    v_has_granular boolean := false;
    v_has_legacy   boolean := false;
    v_out          text[];
BEGIN
    IF p_scope IS NULL OR btrim(p_scope) = '' THEN
        RETURN ARRAY[]::text[];
    END IF;
    v_tokens := regexp_split_to_array(btrim(p_scope), '\s+');
    FOREACH v_tok IN ARRAY v_tokens LOOP
        IF v_tok = '' OR v_tok = 'offline_access' THEN
            CONTINUE;
        ELSIF v_tok = 'mcp:read' THEN
            v_has_granular := true;
            v_granular := array_append(v_granular, 'read');
        ELSIF v_tok = 'mcp:write' THEN
            v_has_granular := true;
            v_granular := array_append(v_granular, 'write');
        ELSIF v_tok = 'mcp:delete' THEN
            v_has_granular := true;
            v_granular := array_append(v_granular, 'delete');
        ELSIF v_tok = 'mcp:share_internal' THEN
            v_has_granular := true;
            v_granular := array_append(v_granular, 'share_internal');
        ELSIF v_tok = 'mcp:share_external' THEN
            v_has_granular := true;
            v_granular := array_append(v_granular, 'share_external');
        ELSIF v_tok = 'mcp' THEN
            v_has_legacy := true;
        END IF;
    END LOOP;
    IF v_has_granular THEN
        IF 'write' = ANY(v_granular) AND NOT ('read' = ANY(v_granular)) THEN
            v_granular := array_append(v_granular, 'read');
        END IF;
        SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
          INTO v_out
          FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
         WHERE a = ANY(v_granular);
        RETURN v_out;
    END IF;
    IF v_has_legacy THEN
        RETURN ARRAY['read', 'write', 'delete'];
    END IF;
    RETURN ARRAY[]::text[];
END;
$$;

CREATE OR REPLACE FUNCTION public._oauth_scope_for_actions(
    p_actions      text[],
    p_keep_offline boolean DEFAULT false
)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_norm  text[] := COALESCE(p_actions, ARRAY[]::text[]);
    v_parts text[] := ARRAY[]::text[];
    v_act   text;
BEGIN
    IF 'write' = ANY(v_norm) AND NOT ('read' = ANY(v_norm)) THEN
        v_norm := array_append(v_norm, 'read');
    END IF;
    FOREACH v_act IN ARRAY v_order LOOP
        IF v_act = ANY(v_norm) THEN
            v_parts := array_append(v_parts, 'mcp:' || v_act);
        END IF;
    END LOOP;
    IF p_keep_offline THEN
        v_parts := array_append(v_parts, 'offline_access');
    END IF;
    RETURN array_to_string(v_parts, ' ');
END;
$$;

CREATE OR REPLACE FUNCTION public._clamp_graph_scope_to_caps(
    p_scope jsonb,
    p_caps  text[]
)
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
SET search_path = ''
AS $$
DECLARE
    v_order         text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_caps          text[] := COALESCE(p_caps, ARRAY[]::text[]);
    v_graphs        jsonb  := '{}'::jsonb;
    v_spaces        jsonb  := '{}'::jsonb;
    v_rebuilt       jsonb  := '{}'::jsonb;
    v_gid           text;
    v_g_acts_json   jsonb;
    v_g_kept        text[];
    v_g_spaces      jsonb;
    v_sid           text;
    v_s_row         jsonb;
    v_s_kept        text[];
    v_kept_g_spaces jsonb;
    v_union         text[];
    v_ordered_union text[];
    v_raw_ok        boolean;
BEGIN
    IF p_scope IS NULL OR COALESCE(p_scope->>'mode', 'all') = 'all' THEN
        RETURN '{"mode":"all"}'::jsonb;
    END IF;
    FOR v_gid, v_g_acts_json IN
        SELECT key, value
          FROM jsonb_each(COALESCE(p_scope->'graphs', '{}'::jsonb))
         ORDER BY key
    LOOP
        SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
          INTO v_g_kept
          FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
         WHERE a = ANY(v_caps)
           AND jsonb_typeof(v_g_acts_json) = 'array'
           AND a IN (SELECT jsonb_array_elements_text(v_g_acts_json));
        IF array_length(v_g_kept, 1) IS NOT NULL THEN
            v_graphs := v_graphs || jsonb_build_object(v_gid, to_jsonb(v_g_kept));
        END IF;
    END LOOP;

    IF NOT (p_scope ? 'spaces') THEN
        RETURN jsonb_build_object('mode', 'selected', 'graphs', v_graphs);
    END IF;

    FOR v_gid, v_g_acts_json IN
        SELECT key, value FROM jsonb_each(v_graphs) ORDER BY key
    LOOP
        v_g_spaces := p_scope->'spaces'->v_gid;
        IF v_g_spaces IS NULL OR jsonb_typeof(v_g_spaces) <> 'object' THEN
            CONTINUE;
        END IF;
        v_kept_g_spaces := '{}'::jsonb;
        v_union := ARRAY[]::text[];
        FOR v_sid, v_s_row IN
            SELECT key, value FROM jsonb_each(v_g_spaces) ORDER BY key
        LOOP
            IF jsonb_typeof(v_s_row) <> 'object' THEN
                CONTINUE;
            END IF;
            SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
              INTO v_s_kept
              FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
             WHERE a IN (SELECT jsonb_array_elements_text(v_g_acts_json))
               AND jsonb_typeof(v_s_row->'actions') = 'array'
               AND a IN (SELECT jsonb_array_elements_text(v_s_row->'actions'));
            IF array_length(v_s_kept, 1) IS NOT NULL THEN
                v_raw_ok := ('read' = ANY(v_s_kept))
                            AND COALESCE((v_s_row->>'allow_raw_sources')::boolean, false);
                v_kept_g_spaces := v_kept_g_spaces || jsonb_build_object(
                    v_sid,
                    jsonb_build_object(
                        'actions', to_jsonb(v_s_kept),
                        'allow_raw_sources', v_raw_ok
                    )
                );
                v_union := v_union || v_s_kept;
            END IF;
        END LOOP;
        IF v_kept_g_spaces <> '{}'::jsonb THEN
            SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
              INTO v_ordered_union
              FROM unnest(v_order) WITH ORDINALITY AS u(a, idx)
             WHERE a = ANY(v_union);
            v_spaces := v_spaces || jsonb_build_object(v_gid, v_kept_g_spaces);
            v_rebuilt := v_rebuilt || jsonb_build_object(v_gid, to_jsonb(v_ordered_union));
        END IF;
    END LOOP;

    IF v_spaces <> '{}'::jsonb THEN
        RETURN jsonb_build_object('mode', 'selected', 'graphs', v_rebuilt, 'spaces', v_spaces);
    END IF;
    RETURN jsonb_build_object('mode', 'selected', 'graphs', '{}'::jsonb);
END;
$$;

REVOKE ALL ON FUNCTION public._oauth_agent_xact_lock(text, text, text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._normalize_agent_actions(jsonb) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._actions_from_api_scopes(jsonb, integer) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._api_scopes_for_actions(text[]) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._actions_from_oauth_scope(text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._oauth_scope_for_actions(text[], boolean) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public._clamp_graph_scope_to_caps(jsonb, text[]) FROM PUBLIC, anon, authenticated;


-- ============================================================================
-- Serialize OAuth mint & rotation RPCs (from 20261013000002) with
-- patch_connected_agent_grant on the shared `_oauth_agent_xact_lock` BEFORE
-- taking any row lock, eliminating READ COMMITTED phantom-row misses and
-- lock-order inversion deadlocks.
-- ============================================================================
CREATE OR REPLACE FUNCTION public.redeem_oauth_code(
    p_code_id             bigint,
    p_code_hash           text,
    p_client_id           text,
    p_user_id             text,
    p_org_id              text,
    p_scope               text,
    p_redemption_id       text,
    p_refresh_id          text,
    p_refresh_hash        text,
    p_access_id           text,
    p_access_hash         text,
    p_now                 timestamptz,
    p_refresh_expires_at  timestamptz,
    p_access_expires_at   timestamptz,
    p_burn                boolean DEFAULT false
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_id bigint;
BEGIN
    PERFORM public._oauth_agent_xact_lock(p_org_id, p_user_id, p_client_id);

    -- If the OAuth agent grant was revoked concurrently with (or after) code
    -- issuance, burn the code and mint ZERO tokens. Deliberate re-authorization
    -- reactivates `agent_grants.status = 'active'` at consent time BEFORE
    -- issuing a new code, so `status = 'revoked'` here is strictly a revoked
    -- session.
    IF EXISTS (
        SELECT 1
          FROM public.agent_grants
         WHERE org_id = p_org_id
           AND user_id = p_user_id
           AND credential_kind = 'oauth'
           AND client_id = p_client_id
           AND status = 'revoked'
           FOR UPDATE
    ) THEN
        UPDATE public.oauth_codes
           SET used_at               = p_now,
               redemption_state      = 'burned',
               redemption_id         = p_redemption_id,
               redemption_settled_at = p_now,
               redemption_note       = 'terminal'
         WHERE id = p_code_id
           AND code_hash = p_code_hash
           AND client_id = p_client_id
           AND user_id = p_user_id
           AND org_id = p_org_id
           AND used_at IS NULL
           AND redemption_state = 'unclaimed'
           AND expires_at > p_now
        RETURNING id INTO v_id;

        IF FOUND THEN
            RETURN jsonb_build_object('status', 'burned');
        END IF;
        RETURN jsonb_build_object('status', 'not_claimable');
    END IF;

    UPDATE public.oauth_codes
       SET used_at               = p_now,
           redemption_state      = 'claimed',
           redemption_id         = p_redemption_id,
           redemption_settled_at = NULL,
           redemption_note       = NULL
     WHERE id = p_code_id
       AND code_hash = p_code_hash
       AND client_id = p_client_id
       AND user_id = p_user_id
       AND org_id = p_org_id
       AND used_at IS NULL
       AND redemption_state = 'unclaimed'
       AND expires_at > p_now
    RETURNING id INTO v_id;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_claimable');
    END IF;

    IF p_burn THEN
        UPDATE public.oauth_codes
           SET redemption_state      = 'burned',
               redemption_settled_at = p_now,
               redemption_note       = 'terminal'
         WHERE id = v_id;
        RETURN jsonb_build_object('status', 'burned');
    END IF;

    INSERT INTO public.oauth_refresh_tokens
        (id, token_hash, client_id, user_id, org_id, scope, expires_at,
         revoked_at, rotated_from, created_at, code_id)
    VALUES
        (p_refresh_id, p_refresh_hash, p_client_id, p_user_id, p_org_id,
         p_scope, p_refresh_expires_at, NULL, NULL, p_now, p_code_id);

    INSERT INTO public.oauth_access_tokens
        (id, token_hash, client_id, user_id, org_id, scope, expires_at,
         revoked_at, refresh_token_id, created_at, code_id)
    VALUES
        (p_access_id, p_access_hash, p_client_id, p_user_id, p_org_id,
         p_scope, p_access_expires_at, NULL, p_refresh_id, p_now, p_code_id);

    RETURN jsonb_build_object('status', 'minted');
END;
$$;

CREATE OR REPLACE FUNCTION public.rotate_oauth_refresh(
    p_prev_refresh_id     text,
    p_refresh_id          text,
    p_refresh_hash        text,
    p_access_id           text,
    p_access_hash         text,
    p_now                 timestamptz,
    p_refresh_expires_at  timestamptz,
    p_access_expires_at   timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_client_id text;
    v_user_id   text;
    v_org_id    text;
    v_scope     text;
    v_code_id   bigint;
BEGIN
    -- Non-locking lookup of immutable identity columns so the shared
    -- `_oauth_agent_xact_lock` is ALWAYS acquired BEFORE any row lock
    -- (identical lock order to `patch_connected_agent_grant`).
    SELECT client_id, user_id, org_id
      INTO v_client_id, v_user_id, v_org_id
      FROM public.oauth_refresh_tokens
     WHERE id = p_prev_refresh_id;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_claimable');
    END IF;

    PERFORM public._oauth_agent_xact_lock(v_org_id, v_user_id, v_client_id);

    UPDATE public.oauth_refresh_tokens
       SET revoked_at = p_now
     WHERE id = p_prev_refresh_id
       AND revoked_at IS NULL
    RETURNING client_id, user_id, org_id, scope, code_id
      INTO v_client_id, v_user_id, v_org_id, v_scope, v_code_id;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_claimable');
    END IF;

    INSERT INTO public.oauth_refresh_tokens
        (id, token_hash, client_id, user_id, org_id, scope, expires_at,
         revoked_at, rotated_from, created_at, code_id)
    VALUES
        (p_refresh_id, p_refresh_hash, v_client_id, v_user_id, v_org_id,
         v_scope, p_refresh_expires_at, NULL, p_prev_refresh_id, p_now,
         v_code_id);

    INSERT INTO public.oauth_access_tokens
        (id, token_hash, client_id, user_id, org_id, scope, expires_at,
         revoked_at, refresh_token_id, created_at, code_id)
    VALUES
        (p_access_id, p_access_hash, v_client_id, v_user_id, v_org_id,
         v_scope, p_access_expires_at, NULL, p_refresh_id, p_now, v_code_id);

    UPDATE public.oauth_access_tokens
       SET revoked_at = p_now
     WHERE refresh_token_id = p_prev_refresh_id
       AND revoked_at IS NULL;

    RETURN jsonb_build_object(
        'status',    'rotated',
        'client_id', v_client_id,
        'user_id',   v_user_id,
        'org_id',    v_org_id,
        'scope',     v_scope,
        'code_id',   v_code_id
    );
END;
$$;

REVOKE ALL ON FUNCTION public.redeem_oauth_code(
    bigint, text, text, text, text, text, text, text, text, text, text,
    timestamptz, timestamptz, timestamptz, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.redeem_oauth_code(
    bigint, text, text, text, text, text, text, text, text, text, text,
    timestamptz, timestamptz, timestamptz, boolean)
    TO service_role;

REVOKE ALL ON FUNCTION public.rotate_oauth_refresh(
    text, text, text, text, text, timestamptz, timestamptz, timestamptz)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.rotate_oauth_refresh(
    text, text, text, text, text, timestamptz, timestamptz, timestamptz)
    TO service_role;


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
    v_order           text[] := ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'];
    v_data_api_scopes text[] := ARRAY['graphs:read', 'graphs:write', 'graphs:delete_content', 'graphs:share_internal', 'graphs:share_external'];
    v_existing        record;
    v_has_existing    boolean := false;
    v_grant           record;
    v_key             record;
    v_has_key         boolean := false;
    v_user_acts       text[];
    v_req_caps        text[];
    v_key_acts        text[];
    v_base_caps       text[];
    v_final_caps      text[];
    v_initial_scope   jsonb;
    v_final_scope     jsonb;
    v_final_status    text;
    v_before_snapshot jsonb;
    v_cur_scopes      jsonb;
    v_raw_extras      jsonb;
    v_kept_extras     jsonb;
    v_was_legacy      boolean;
    v_new_key_scopes  jsonb;
    v_rt_ids          text[] := ARRAY[]::text[];
    v_rt_scopes       text[] := ARRAY[]::text[];
    v_at_ids          text[] := ARRAY[]::text[];
    v_at_scopes       text[] := ARRAY[]::text[];
    v_live_union      text[] := ARRAY[]::text[];
    v_has_live_tokens boolean := false;
    v_tok             record;
    v_tok_caps        text[];
    v_target_caps     text[];
    v_keep_offline    boolean;
    v_new_tok_scope   text;
    v_i               integer;
    v_gid             text;
    v_g_acts_json     jsonb;
    v_g_act           text;
    v_audit_detail    jsonb;
    v_audit_persisted boolean := false;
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
        END IF;

        IF v_new_key_scopes IS DISTINCT FROM v_cur_scopes THEN
            UPDATE public.api_keys
               SET scopes = v_new_key_scopes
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


CREATE OR REPLACE FUNCTION public.get_oauth_clients_by_ids(
    p_client_ids text[]
)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT COALESCE(
        jsonb_agg(
            jsonb_build_object(
                'id',                         c.id,
                'client_name',                c.client_name,
                'redirect_uris',              c.redirect_uris,
                'grant_types',                c.grant_types,
                'response_types',             c.response_types,
                'token_endpoint_auth_method', c.token_endpoint_auth_method,
                'scope',                      c.scope,
                'created_at',                 c.created_at,
                'revoked_at',                 c.revoked_at
            )
            ORDER BY c.id
        ),
        '[]'::jsonb
    )
    FROM public.oauth_clients AS c
    WHERE c.id = ANY(COALESCE(p_client_ids, ARRAY[]::text[]))
      AND c.revoked_at IS NULL;
$$;

REVOKE ALL ON FUNCTION public.get_oauth_clients_by_ids(text[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_oauth_clients_by_ids(text[])
    TO service_role;
