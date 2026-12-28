-- ============================================================================
-- Migration 20261228030000: connected-agent grants + OAuth token last-used (#17583)
-- ----------------------------------------------------------------------------
-- Perm-W3 (#17583). Additive and reversible.
--
--   1. `public.agent_grants` — one row per connected agent credential:
--      an OAuth 2.1 grant keyed by (org_id, user_id, client_id), or a
--      user-owned personal agent key keyed by key_id. It carries the live
--      editable capability ceiling (`capabilities`: flat action names
--      read/write/delete/share_internal/share_external), the per-graph matrix
--      (a JSON object: {"mode":"all"} or {"mode":"selected","graphs":{gid:[...]}}),
--      optionally with a nested "spaces" map keyed by graph_id then
--      scope_id, each carrying actions and allow_raw_sources,
--      and the status (active | paused | revoked). Effective permissions are
--      always User ∩ Agent: the resolver intersects this row with the owning
--      human's CURRENT membership role and accessible graphs on every request,
--      so a role downgrade / removal / lost graph access takes effect on the
--      very next call without waiting for token expiry.
--   2. `oauth_access_tokens.last_used_at` — the last-used timestamp the
--      connected-agents self-service listing renders. Best-effort telemetry
--      (coalesced like api_keys.last_used_at), never an auth decision.
--   3. `graphs.restricted` — additive consent-matrix flag: a restricted graph
--      is unchecked by default on the OAuth consent screen (D16-A).
--
-- Service-role only: RLS enabled, no anon/authenticated grant (matches the
-- oauth_* credential tables). Policy remains in Python, not SQL.
--
-- Reversible rollback:
--   ALTER TABLE public.graphs DROP COLUMN IF EXISTS restricted;
--   ALTER TABLE public.oauth_access_tokens DROP COLUMN IF EXISTS last_used_at;
--   DROP TABLE IF EXISTS public.agent_grants;
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.agent_grants (
    agent_id        text PRIMARY KEY,
    org_id          text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    user_id         text NOT NULL,
    credential_kind text NOT NULL CHECK (credential_kind IN ('oauth', 'api_key')),
    client_id       text,
    key_id          text,
    label           text NOT NULL DEFAULT '',
    capabilities    jsonb NOT NULL DEFAULT '[]'::jsonb,
    graph_scope     jsonb NOT NULL DEFAULT '{"mode": "all"}'::jsonb,
    status          text NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'paused', 'revoked')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    last_used_at    timestamptz,
    revoked_at      timestamptz,
    CHECK (jsonb_typeof(capabilities) = 'array'),
    CHECK (jsonb_typeof(graph_scope) = 'object')
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_grants_oauth
    ON public.agent_grants (org_id, user_id, client_id)
    WHERE credential_kind = 'oauth';
CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_grants_key
    ON public.agent_grants (key_id)
    WHERE credential_kind = 'api_key' AND key_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_agent_grants_user_org
    ON public.agent_grants (user_id, org_id);

ALTER TABLE public.agent_grants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.agent_grants FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.agent_grants TO service_role;
DROP POLICY IF EXISTS agent_grants_service_role_all ON public.agent_grants;
CREATE POLICY agent_grants_service_role_all ON public.agent_grants
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.oauth_access_tokens
    ADD COLUMN IF NOT EXISTS last_used_at timestamptz;

COMMENT ON COLUMN public.oauth_access_tokens.last_used_at IS
    'Best-effort last-used telemetry for connected-agent listings (#17583); never an auth decision.';

ALTER TABLE public.graphs
    ADD COLUMN IF NOT EXISTS restricted boolean NOT NULL DEFAULT false;

COMMENT ON COLUMN public.graphs.restricted IS
    'Consent-matrix flag (#17583): restricted graphs default all four permission columns OFF and are unchecked on the OAuth consent screen.';
