-- ============================================================================
-- Migration 20261225000000: asymmetric key read scope + provision_api_key_v2
-- ----------------------------------------------------------------------------
-- Wave 1A (#17316). Pure additive: existing keys keep read_scope_mode='legacy'
-- and read_graph_ids='[]' (the pre-Wave-1A behavior). The new RPC is versioned
-- as provision_api_key_v2 rather than adding defaulted parameters to
-- provision_api_key: CREATE OR REPLACE cannot change a function's argument
-- list, and a second same-name overload with trailing defaults creates call
-- ambiguity. provision_api_key is left byte-identical.
-- ============================================================================

ALTER TABLE public.api_keys
    ADD COLUMN IF NOT EXISTS read_scope_mode text NOT NULL DEFAULT 'legacy';
ALTER TABLE public.api_keys
    ADD COLUMN IF NOT EXISTS read_graph_ids jsonb NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE public.api_keys
    DROP CONSTRAINT IF EXISTS chk_api_keys_read_scope_mode;
ALTER TABLE public.api_keys
    ADD CONSTRAINT chk_api_keys_read_scope_mode
    CHECK (read_scope_mode IN ('legacy', 'selected', 'all'));

ALTER TABLE public.api_keys
    DROP CONSTRAINT IF EXISTS chk_api_keys_read_graph_ids_array;
ALTER TABLE public.api_keys
    ADD CONSTRAINT chk_api_keys_read_graph_ids_array
    CHECK (jsonb_typeof(read_graph_ids) = 'array');

-- legacy/all carry no explicit extra read set; a non-empty list there would
-- look like a grant while the mode silently ignores it. Reject at write time.
ALTER TABLE public.api_keys
    DROP CONSTRAINT IF EXISTS chk_api_keys_read_scope_mode_ids_consistent;
ALTER TABLE public.api_keys
    ADD CONSTRAINT chk_api_keys_read_scope_mode_ids_consistent
    CHECK (read_scope_mode = 'selected' OR read_graph_ids = '[]'::jsonb);

COMMENT ON COLUMN public.api_keys.read_scope_mode IS
    'Asymmetric key read policy: legacy (pre-Wave-1A), selected (primary + read_graph_ids), all (explicit all-graph read).';
COMMENT ON COLUMN public.api_keys.read_graph_ids IS
    'JSON array of real graph g_<hex> ids granted additional read access when read_scope_mode=selected. Empty for legacy/all.';

CREATE OR REPLACE FUNCTION public.provision_api_key_v2(
    p_org_id            text,
    p_key_id            text,
    p_lookup_hash       text,
    p_key_prefix        text,
    p_created_via       text,
    p_created_by        text,
    p_created_at        timestamptz,
    p_expires_at        timestamptz,
    p_name              text,
    p_graph_id          text,
    p_scopes            jsonb,
    p_created_by_key_id text,
    p_delegation_depth  integer,
    p_max_api_keys      integer,
    p_cap_slot_credit   integer DEFAULT 0,
    p_read_scope_mode   text DEFAULT 'legacy',
    p_read_graph_ids    jsonb DEFAULT '[]'::jsonb
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_org_id   text;
    v_live     integer;
    v_bad      integer;
    v_read_ids jsonb := '[]'::jsonb;
    v_gid      text;
BEGIN
    SELECT id INTO v_org_id
      FROM public.organizations
     WHERE id = p_org_id
     FOR NO KEY UPDATE;
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'provision_api_key_v2: org not found';
    END IF;

    IF p_max_api_keys IS NOT NULL THEN
        v_live := public.api_key_slot_count(p_org_id, p_created_at);
        IF v_live - COALESCE(p_cap_slot_credit, 0) >= p_max_api_keys THEN
            RAISE EXCEPTION 'provision_api_key_v2: key cap reached';
        END IF;
    END IF;

    IF p_read_scope_mode IS NULL
       OR p_read_scope_mode NOT IN ('legacy', 'selected', 'all') THEN
        RAISE EXCEPTION 'provision_api_key_v2: invalid read_scope_mode';
    END IF;
    IF p_read_graph_ids IS NULL
       OR pg_catalog.jsonb_typeof(p_read_graph_ids) <> 'array' THEN
        RAISE EXCEPTION 'provision_api_key_v2: read_graph_ids must be a JSON array';
    END IF;
    IF pg_catalog.jsonb_array_length(p_read_graph_ids) > 50 THEN
        RAISE EXCEPTION 'provision_api_key_v2: read_graph_ids exceeds 50 entries';
    END IF;
    IF p_read_scope_mode IN ('legacy', 'all')
       AND p_read_graph_ids <> '[]'::jsonb THEN
        RAISE EXCEPTION 'provision_api_key_v2: read_graph_ids must be empty for this mode';
    END IF;

    SELECT count(*) INTO v_bad
      FROM pg_catalog.jsonb_array_elements(p_read_graph_ids) AS e(elem)
     WHERE pg_catalog.jsonb_typeof(e.elem) <> 'string'
        OR (e.elem #>> '{}') IS NULL
        OR (e.elem #>> '{}') = ''
        OR (e.elem #>> '{}') = 'default';
    IF v_bad > 0 THEN
        RAISE EXCEPTION 'provision_api_key_v2: read_graph_ids entries must be non-empty strings and never default';
    END IF;

    SELECT COALESCE(pg_catalog.jsonb_agg(elem ORDER BY elem), '[]'::jsonb)
      INTO v_read_ids
      FROM (
        SELECT DISTINCT t.elem
          FROM pg_catalog.jsonb_array_elements_text(p_read_graph_ids) AS t(elem)
      ) AS d;

    IF p_graph_id IS NOT NULL THEN
        IF p_graph_id = 'default' OR NOT EXISTS (
            SELECT 1 FROM public.graphs g
             WHERE g.id = p_graph_id
               AND g.org_id = p_org_id
               AND g.status = 'active') THEN
            RAISE EXCEPTION 'provision_api_key_v2: graph not found or not active: %', p_graph_id;
        END IF;
    END IF;

    FOR v_gid IN
        SELECT t.elem
          FROM pg_catalog.jsonb_array_elements_text(v_read_ids) AS t(elem)
    LOOP
        IF v_gid = 'default' OR NOT EXISTS (
            SELECT 1 FROM public.graphs g
             WHERE g.id = v_gid
               AND g.org_id = p_org_id
               AND g.status = 'active') THEN
            RAISE EXCEPTION 'provision_api_key_v2: read graph not found or not active: %', v_gid;
        END IF;
    END LOOP;

    INSERT INTO public.api_keys (id, org_id, lookup_hash, key_prefix, created_via,
                                 created_by, created_at, revoked_at, expires_at,
                                 name, graph_id, scopes, created_by_key_id,
                                 delegation_depth, read_scope_mode, read_graph_ids)
    VALUES (p_key_id, p_org_id, p_lookup_hash, p_key_prefix, p_created_via,
            p_created_by, p_created_at, NULL, p_expires_at,
            p_name, p_graph_id, COALESCE(p_scopes, '[]'::jsonb),
            p_created_by_key_id, p_delegation_depth,
            p_read_scope_mode, v_read_ids);
END;
$$;

REVOKE ALL ON FUNCTION public.provision_api_key_v2(text, text, text, text, text,
                                                   text, timestamptz, timestamptz,
                                                   text, text, jsonb, text, integer,
                                                   integer, integer, text, jsonb)
    FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.provision_api_key_v2(text, text, text, text, text,
                                                      text, timestamptz, timestamptz,
                                                      text, text, jsonb, text, integer,
                                                      integer, integer, text, jsonb)
    TO service_role;
