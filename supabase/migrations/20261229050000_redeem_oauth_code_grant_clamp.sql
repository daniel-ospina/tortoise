-- ============================================================================
-- Migration 20261229050000: Clamp redeem_oauth_code against narrowed grants (#17700)
-- ----------------------------------------------------------------------------
-- Follow-up to 20261229040000_connected_agent_rpcs.sql (#17666 / #17670).
-- Under the shared `public._oauth_agent_xact_lock(org_id, user_id, client_id)`,
-- `redeem_oauth_code` previously checked only `agent_grants.status = 'revoked'`.
-- If a concurrent `patch_connected_agent_grant` narrowed an active OAuth grant's
-- capabilities (e.g. Read+Write -> Read-only) before a waiting `redeem_oauth_code`
-- executed, the waiting redemption inserted stale wide `p_scope` rows into
-- `oauth_refresh_tokens` and `oauth_access_tokens`.
--
-- This migration updates `public.redeem_oauth_code` in place (identical
-- signature, SECURITY DEFINER, `SET search_path = ''`, and `service_role`-only
-- EXECUTE grants) to:
--   1. Lock the matching `agent_grants` row (`FOR UPDATE`) under
--      `_oauth_agent_xact_lock`.
--   2. Burn the code and mint zero tokens if `status = 'revoked'`.
--   3. If the locked active grant's capabilities are narrower than `p_scope`,
--      clamp the minted token scope to the intersection of code and grant
--      capabilities (preserving `offline_access`), or burn the code with zero
--      minted tokens when the intersection is empty.
--   4. Return `{"status": "minted", "scope": v_mint_scope}` so
--      `tortoise.oauth._redeem_code_rpc` reports the exact persisted scope.
--
-- Reversible rollback: re-apply `redeem_oauth_code` from
-- `20261229040000_connected_agent_rpcs.sql`.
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
    v_id              bigint;
    v_grant_status    text;
    v_grant_caps_json jsonb;
    v_has_grant       boolean := false;
    v_code_caps       text[];
    v_grant_caps      text[];
    v_clamped_caps    text[];
    v_keep_offline    boolean;
    v_mint_scope      text := p_scope;
BEGIN
    PERFORM public._oauth_agent_xact_lock(p_org_id, p_user_id, p_client_id);

    -- Lock the OAuth agent grant row (if any) under `_oauth_agent_xact_lock` so
    -- concurrent revocation or capability narrowing cannot race with minting.
    -- Deliberate re-authorization updates `agent_grants` at consent time BEFORE
    -- inserting `oauth_codes`, so a revoked row or narrower capability ceiling
    -- observed here is strictly a concurrent/subsequent restriction.
    SELECT status, capabilities
      INTO v_grant_status, v_grant_caps_json
      FROM public.agent_grants
     WHERE org_id = p_org_id
       AND user_id = p_user_id
       AND credential_kind = 'oauth'
       AND client_id = p_client_id
     ORDER BY agent_id
     LIMIT 1
       FOR UPDATE;
    v_has_grant := FOUND;

    IF v_has_grant AND v_grant_status = 'revoked' THEN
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

    IF v_has_grant AND NOT p_burn THEN
        v_code_caps := public._actions_from_oauth_scope(p_scope);
        IF cardinality(v_code_caps) > 0 THEN
            v_grant_caps := public._normalize_agent_actions(v_grant_caps_json);
            IF NOT (v_code_caps <@ v_grant_caps) THEN
                SELECT COALESCE(array_agg(a ORDER BY idx), ARRAY[]::text[])
                  INTO v_clamped_caps
                  FROM unnest(ARRAY['read', 'write', 'delete', 'share_internal', 'share_external'])
                       WITH ORDINALITY AS u(a, idx)
                 WHERE a = ANY(v_code_caps) AND a = ANY(v_grant_caps);
                IF cardinality(v_clamped_caps) = 0 THEN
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
                v_keep_offline := 'offline_access' = ANY(
                    regexp_split_to_array(btrim(p_scope), '\s+'));
                v_mint_scope := public._oauth_scope_for_actions(
                    v_clamped_caps, v_keep_offline);
            END IF;
        END IF;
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
         v_mint_scope, p_refresh_expires_at, NULL, NULL, p_now, p_code_id);

    INSERT INTO public.oauth_access_tokens
        (id, token_hash, client_id, user_id, org_id, scope, expires_at,
         revoked_at, refresh_token_id, created_at, code_id)
    VALUES
        (p_access_id, p_access_hash, p_client_id, p_user_id, p_org_id,
         v_mint_scope, p_access_expires_at, NULL, p_refresh_id, p_now, p_code_id);

    RETURN jsonb_build_object('status', 'minted', 'scope', v_mint_scope);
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
