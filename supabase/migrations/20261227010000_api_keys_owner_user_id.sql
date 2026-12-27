-- ============================================================================
-- Migration 20261227010000: api_keys.owner_user_id (key holder) (#8692)
-- ----------------------------------------------------------------------------
-- Phase 3 of the #2427 team permission model (#8692).
--
-- Pure additive and reversible:
--   1. Adds nullable `owner_user_id text` to `public.api_keys` (distinct from
--      `created_by`, which records the minter). NULL means org-owned / shared
--      (admin/owner-managed only).
--   2. Backfills self-service bootstrap session keys (`created_via = 'bootstrap'`)
--      to `owner_user_id = created_by` when `created_by` is a real user id;
--      every other existing row stays NULL (org-owned).
--   3. Adds a partial index on `(org_id, owner_user_id)` for holder lookups.
--   4. Updates `public.session_key_mint` (preserving its exact 10-parameter
--      signature) so new bootstrap mints stamp `owner_user_id = p_user_id`
--      while recovery mints keep `owner_user_id = NULL`.
--
-- Reversible rollback:
--   DROP INDEX IF EXISTS public.idx_api_keys_org_owner_user_id;
--   ALTER TABLE public.api_keys DROP COLUMN IF EXISTS owner_user_id;
--   (and restore session_key_mint from 20261001000002)
-- ============================================================================

DO $$
BEGIN
    -- Bind the one-time legacy bootstrap backfill to FIRST creation of the
    -- column so replaying this migration against an already-migrated database
    -- never overwrites an explicitly org-owned (owner_user_id IS NULL) row.
    IF NOT EXISTS (
        SELECT 1
          FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name = 'api_keys'
           AND column_name = 'owner_user_id'
    ) THEN
        ALTER TABLE public.api_keys
            ADD COLUMN owner_user_id text;

        UPDATE public.api_keys
           SET owner_user_id = created_by
         WHERE created_via = 'bootstrap'
           AND owner_user_id IS NULL
           AND created_by IS NOT NULL
           AND created_by <> ''
           AND created_by <> 'api';
    END IF;
END $$;

COMMENT ON COLUMN public.api_keys.owner_user_id IS
    'Key holder user_id (#8692), distinct from created_by (minter). NULL = org-owned/shared (admin-managed only).';

CREATE INDEX IF NOT EXISTS idx_api_keys_org_owner_user_id
    ON public.api_keys (org_id, owner_user_id)
    WHERE owner_user_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.session_key_mint(
    p_org_id        text,
    p_user_id       text,
    p_purpose       text,
    p_key_id        text,
    p_lookup_hash   text,
    p_key_prefix    text,
    p_created_at    timestamptz,
    p_expires_at    timestamptz,
    p_max_api_keys  integer,
    p_bootstrap_cap integer DEFAULT 3
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_org_id     text;
    v_live       integer;
    v_recheck    integer;
    v_other_id   text;
    v_rot_id     text;
    v_rot_prefix text;
    v_rotated    boolean := false;
    v_boot       integer;
BEGIN
    -- Serialization point (fail closed on a zero-row lock)
    SELECT id INTO v_org_id
      FROM public.organizations
     WHERE id = p_org_id
     FOR NO KEY UPDATE;
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'session_key_mint: org not found';
    END IF;

    IF p_purpose = 'bootstrap' THEN
        IF p_expires_at IS NULL THEN
            RAISE EXCEPTION 'session_key_mint: bootstrap requires an expiry';
        END IF;
        SELECT count(*) INTO v_boot
          FROM public.api_keys
         WHERE org_id = p_org_id
           AND created_via = 'bootstrap'
           AND created_by = p_user_id
           AND revoked_at IS NULL
           AND (expires_at IS NULL OR expires_at > p_created_at);
        IF v_boot >= COALESCE(p_bootstrap_cap, 3) THEN
            RAISE EXCEPTION 'session_key_mint: bootstrap cap reached';
        END IF;
    ELSE
        IF p_max_api_keys IS NOT NULL THEN
            v_live := public.api_key_slot_count(p_org_id, p_created_at);
            IF v_live >= p_max_api_keys THEN
                SELECT id INTO v_other_id
                  FROM public.api_keys
                 WHERE org_id = p_org_id
                   AND revoked_at IS NULL
                   AND created_by IS NOT NULL
                   AND created_by <> p_user_id
                   AND (created_via IS NULL OR created_via <> 'bootstrap')
                   AND (expires_at IS NULL OR expires_at > p_created_at)
                 ORDER BY created_at ASC NULLS FIRST
                 LIMIT 1;
                IF v_other_id IS NOT NULL THEN
                    UPDATE public.api_keys
                       SET revoked_at = p_created_at
                     WHERE id = v_other_id;
                    v_recheck := public.api_key_slot_count(p_org_id, p_created_at);
                    IF v_recheck >= p_max_api_keys THEN
                        RAISE EXCEPTION 'session_key_mint: key limit reached';
                    END IF;
                ELSE
                    SELECT id, key_prefix INTO v_rot_id, v_rot_prefix
                      FROM public.api_keys
                     WHERE org_id = p_org_id
                       AND revoked_at IS NULL
                       AND created_by IS NULL
                       AND (created_via IS NULL OR created_via <> 'bootstrap')
                     ORDER BY created_at ASC NULLS FIRST
                     LIMIT 1;
                    IF v_rot_id IS NULL THEN
                        SELECT id, key_prefix INTO v_rot_id, v_rot_prefix
                          FROM public.api_keys
                         WHERE org_id = p_org_id
                           AND revoked_at IS NULL
                           AND created_by = p_user_id
                           AND created_via = 'recovery'
                         ORDER BY (last_used_at IS NOT NULL) ASC,
                                  last_used_at ASC NULLS FIRST,
                                  created_at ASC NULLS FIRST
                         LIMIT 1;
                    END IF;
                    IF v_rot_id IS NULL THEN
                        SELECT id, key_prefix INTO v_rot_id, v_rot_prefix
                          FROM public.api_keys
                         WHERE org_id = p_org_id
                           AND revoked_at IS NULL
                           AND created_by = p_user_id
                           AND created_via = 'bootstrap'
                         ORDER BY created_at ASC NULLS FIRST
                         LIMIT 1;
                    END IF;
                    IF v_rot_id IS NULL THEN
                        RAISE EXCEPTION 'session_key_mint: key limit reached';
                    END IF;
                    UPDATE public.api_keys
                       SET revoked_at = p_created_at
                     WHERE id = v_rot_id;
                    v_recheck := public.api_key_slot_count(p_org_id, p_created_at);
                    IF v_recheck >= p_max_api_keys THEN
                        RAISE EXCEPTION 'session_key_mint: key limit reached';
                    END IF;
                    v_rotated := true;
                END IF;
            END IF;
        END IF;
    END IF;

    INSERT INTO public.api_keys (id, org_id, lookup_hash, key_prefix, created_via,
                                 created_by, owner_user_id, created_at, revoked_at,
                                 expires_at)
    VALUES (p_key_id, p_org_id, p_lookup_hash, p_key_prefix,
            CASE WHEN p_purpose = 'bootstrap' THEN 'bootstrap' ELSE 'recovery' END,
            p_user_id,
            CASE WHEN p_purpose = 'bootstrap' THEN p_user_id ELSE NULL END,
            p_created_at, NULL, p_expires_at);

    RETURN jsonb_build_object(
        'rotated', v_rotated,
        'rotated_key_prefix', v_rot_prefix
    );
END;
$$;

REVOKE ALL ON FUNCTION public.session_key_mint(text, text, text, text, text, text,
                                               timestamptz, timestamptz, integer, integer)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.session_key_mint(text, text, text, text, text, text,
                                                  timestamptz, timestamptz, integer, integer)
    TO service_role;
