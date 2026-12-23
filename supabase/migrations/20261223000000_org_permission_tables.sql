-- Organization-scoped permission data. Only the service role can read or write it.
CREATE TABLE IF NOT EXISTS public.org_permission_settings (
    org_id text PRIMARY KEY REFERENCES public.organizations(id) ON DELETE CASCADE,
    enabled boolean NOT NULL DEFAULT false,
    mode text NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'shadow', 'enforce')),
    default_space_id text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text
);

CREATE TABLE IF NOT EXISTS public.org_permission_spaces (
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    scope_id text NOT NULL,
    name text NOT NULL DEFAULT '',
    preset text NOT NULL CHECK (preset IN ('org_open', 'team_scoped', 'restricted_exec_hr_finance')),
    description text NOT NULL DEFAULT '',
    is_public_queryable boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, scope_id),
    CHECK (NOT (is_public_queryable AND preset = 'restricted_exec_hr_finance'))
);

CREATE TABLE IF NOT EXISTS public.org_permission_grants (
    grant_id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    principal_id text NOT NULL,
    principal_type text NOT NULL DEFAULT 'user' CHECK (principal_type IN ('user', 'api_key')),
    scope_id text NOT NULL,
    grant_kind text NOT NULL CHECK (grant_kind IN ('owner', 'steward', 'preset', 'jit')),
    expires_at timestamptz,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
    granted_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    FOREIGN KEY (org_id, scope_id) REFERENCES public.org_permission_spaces(org_id, scope_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS org_permission_grants_status_idx
    ON public.org_permission_grants (org_id, status, grant_id);
CREATE INDEX IF NOT EXISTS org_permission_grants_principal_idx
    ON public.org_permission_grants (org_id, principal_id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'api_keys_id_org_id_key'
          AND conrelid = 'public.api_keys'::regclass
    ) THEN
        ALTER TABLE public.api_keys
            ADD CONSTRAINT api_keys_id_org_id_key UNIQUE (id, org_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.org_permission_key_bindings (
    key_id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_id text,
    binding_mode text NOT NULL DEFAULT 'space_scoped' CHECK (binding_mode IN ('space_scoped', 'inherit_creator')),
    allowed_scope_ids text[] NOT NULL DEFAULT '{}',
    public_slug text UNIQUE,
    label text NOT NULL DEFAULT '',
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    FOREIGN KEY (key_id, org_id) REFERENCES public.api_keys(id, org_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS org_permission_key_bindings_org_idx
    ON public.org_permission_key_bindings (org_id, key_id);
CREATE INDEX IF NOT EXISTS org_permission_key_bindings_active_slug_idx
    ON public.org_permission_key_bindings (public_slug)
    WHERE public_slug IS NOT NULL AND revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS public.org_item_scopes (
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_namespace text NOT NULL DEFAULT '',
    item_id text NOT NULL,
    scope_id text NOT NULL,
    assigned_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- This index also supports graph-local keyset pagination by item_id.
    PRIMARY KEY (org_id, graph_namespace, item_id),
    FOREIGN KEY (org_id, scope_id) REFERENCES public.org_permission_spaces(org_id, scope_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS org_item_scopes_item_idx ON public.org_item_scopes (org_id, item_id);
CREATE INDEX IF NOT EXISTS org_item_scopes_scope_idx ON public.org_item_scopes (org_id, scope_id);

CREATE TABLE IF NOT EXISTS public.org_permission_audit (
    id bigserial PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    event_type text NOT NULL,
    principal_id text NOT NULL DEFAULT '',
    scope_id text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS org_permission_audit_recent_idx
    ON public.org_permission_audit (org_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS org_permission_audit_event_idx
    ON public.org_permission_audit (org_id, event_type, created_at DESC);

CREATE TABLE IF NOT EXISTS public.org_permission_quarantine (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_namespace text NOT NULL DEFAULT '',
    principal_id text NOT NULL DEFAULT '',
    source_scope_id text,
    target_scope_id text NOT NULL,
    item_id text,
    content_preview text NOT NULL DEFAULT '',
    reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
    reviewed_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz
);
CREATE INDEX IF NOT EXISTS org_permission_quarantine_status_idx
    ON public.org_permission_quarantine (org_id, status, created_at DESC);

ALTER TABLE public.org_permission_settings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_settings FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_settings TO service_role;
DROP POLICY IF EXISTS org_permission_settings_service_role_all ON public.org_permission_settings;
CREATE POLICY org_permission_settings_service_role_all ON public.org_permission_settings
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_permission_spaces ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_spaces FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_spaces TO service_role;
DROP POLICY IF EXISTS org_permission_spaces_service_role_all ON public.org_permission_spaces;
CREATE POLICY org_permission_spaces_service_role_all ON public.org_permission_spaces
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_permission_grants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_grants FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_grants TO service_role;
DROP POLICY IF EXISTS org_permission_grants_service_role_all ON public.org_permission_grants;
CREATE POLICY org_permission_grants_service_role_all ON public.org_permission_grants
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_permission_key_bindings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_key_bindings FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_key_bindings TO service_role;
DROP POLICY IF EXISTS org_permission_key_bindings_service_role_all ON public.org_permission_key_bindings;
CREATE POLICY org_permission_key_bindings_service_role_all ON public.org_permission_key_bindings
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_item_scopes ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_item_scopes FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_item_scopes TO service_role;
DROP POLICY IF EXISTS org_item_scopes_service_role_all ON public.org_item_scopes;
CREATE POLICY org_item_scopes_service_role_all ON public.org_item_scopes
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_permission_audit ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_audit FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_audit TO service_role;
DROP POLICY IF EXISTS org_permission_audit_service_role_all ON public.org_permission_audit;
CREATE POLICY org_permission_audit_service_role_all ON public.org_permission_audit
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_permission_quarantine ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_permission_quarantine FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_permission_quarantine TO service_role;
DROP POLICY IF EXISTS org_permission_quarantine_service_role_all ON public.org_permission_quarantine;
CREATE POLICY org_permission_quarantine_service_role_all ON public.org_permission_quarantine
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON SEQUENCE public.org_permission_audit_id_seq FROM PUBLIC, anon, authenticated;
GRANT USAGE, SELECT ON SEQUENCE public.org_permission_audit_id_seq TO service_role;

CREATE OR REPLACE FUNCTION public.upsert_org_item_scopes(
    p_org_id text,
    p_graph_namespace text,
    p_items jsonb,
    p_assigned_by text DEFAULT NULL,
    p_overwrite boolean DEFAULT true
) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
    affected integer;
BEGIN
    IF p_overwrite THEN
        INSERT INTO public.org_item_scopes (org_id, graph_namespace, item_id, scope_id, assigned_by)
        SELECT p_org_id, p_graph_namespace, item_id, scope_id, p_assigned_by
        FROM jsonb_to_recordset(p_items) AS items(item_id text, scope_id text)
        ON CONFLICT (org_id, graph_namespace, item_id) DO UPDATE
        SET scope_id = EXCLUDED.scope_id, assigned_by = EXCLUDED.assigned_by, updated_at = now();
    ELSE
        INSERT INTO public.org_item_scopes (org_id, graph_namespace, item_id, scope_id, assigned_by)
        SELECT p_org_id, p_graph_namespace, item_id, scope_id, p_assigned_by
        FROM jsonb_to_recordset(p_items) AS items(item_id text, scope_id text)
        ON CONFLICT (org_id, graph_namespace, item_id) DO NOTHING;
    END IF;
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected;
END;
$$;

REVOKE ALL ON FUNCTION public.upsert_org_item_scopes(text, text, jsonb, text, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.upsert_org_item_scopes(text, text, jsonb, text, boolean)
    TO service_role;
