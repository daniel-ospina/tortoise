-- ============================================================================
-- Migration 20261212000002: Shared analytic-feed Postgres staging & connectors
-- widening (#15910, #15899; INTEGRATION-ARCHITECTURE.md rev 7 §2.2, §3.1, §4)
-- ----------------------------------------------------------------------------
-- Idempotent forward migration sorting strictly after 20261211000001.
--
-- 1. Widens public.connectors:
--    - source_type CHECK adds 'stripe', 'posthog', 'supabase_app',
--      'supabase_waitlist'
--    - adds graph_id TEXT (pinned target graph ID), admission_scope TEXT
--      (default 'org:default'), and config_generation INTEGER (monotonic
--      fencing token so a stale sync worker cannot advance sync_cursor or
--      clobber a newer generation's status)
--    - re-applies REVOKE ALL + column-level GRANT SELECT excluding
--      credential_enc (the 0006 pattern: a bare `REVOKE SELECT (col)` is a
--      NO-OP while the role holds table-level SELECT)
-- 2. Adds shared PII-minimized staging tables (strictly upstream of live_write;
--    NEVER a rebuild_all authority — INTEGRATION-ARCHITECTURE.md rev 7 §2.2):
--    - public.connector_snapshot_runs
--    - public.connector_snapshot_rows
--    - public.connector_erasure_tombstones
--
-- ⛔ credential_enc is NEVER granted to `authenticated`: it stays readable only
-- through the service-role seam (`supabase_control.connector_*`), exactly as
-- 20261001000003_connectors.sql established.
-- ⛔ SELECT-only for `authenticated` on every table here, matching every other
-- control-plane table in the tree. All writes go through the service-role seam.
-- ============================================================================

-- ── 1. public.connectors widening ───────────────────────────────────────────

ALTER TABLE public.connectors
    ADD COLUMN IF NOT EXISTS graph_id TEXT,
    ADD COLUMN IF NOT EXISTS admission_scope TEXT NOT NULL DEFAULT 'org:default',
    ADD COLUMN IF NOT EXISTS config_generation INTEGER NOT NULL DEFAULT 1
        CHECK (config_generation >= 1);

-- Drop any prior source_type CHECK constraint (named or auto-named) safely.
-- A migration that re-asserts the vocabulary must not depend on the name a
-- previous revision happened to give it.
DO $$
DECLARE
    con_name TEXT;
BEGIN
    FOR con_name IN
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'connectors'
          AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) ILIKE '%source_type%'
    LOOP
        EXECUTE format('ALTER TABLE public.connectors DROP CONSTRAINT IF EXISTS %I', con_name);
    END LOOP;
END $$;

ALTER TABLE public.connectors
    ADD CONSTRAINT connectors_source_type_check CHECK (source_type IN (
        'github', 'slack', 'linear', 'google_drive',
        'confluence', 'notion', 'asana',
        'stripe', 'posthog', 'supabase_app', 'supabase_waitlist'
    ));

-- Re-assert column-level protection. ⛔ credential_enc is the ONE column this
-- grant must never name; a default PostgREST `select=*` is DENIED for
-- anon/authenticated, so the ciphertext stays behind the service-role seam.
REVOKE ALL ON public.connectors FROM anon, authenticated, public;

GRANT SELECT (
    id, org_id, source_type, config, sync_status, sync_cursor,
    last_sync_at, last_error, graph_id, admission_scope, config_generation,
    created_at, updated_at
) ON public.connectors TO authenticated;

-- ── 2. public.connector_snapshot_runs ───────────────────────────────────────
-- One row per provider sync pass. `payload_hash` and `definition_version` are
-- what make a staged snapshot reproducible without being authoritative: the
-- graph is rebuilt from the record/journal, never from this table (§2.2).

CREATE TABLE IF NOT EXISTS public.connector_snapshot_runs (
    run_id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                    TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_id                  TEXT NOT NULL,
    connector_id              UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    config_generation         INTEGER NOT NULL CHECK (config_generation >= 1),
    provider                  TEXT NOT NULL CHECK (provider IN (
                                  'stripe', 'posthog', 'supabase_app', 'supabase_waitlist'
                              )),
    period_start              timestamptz NOT NULL,
    period_end                timestamptz NOT NULL,
    observed_at               timestamptz NOT NULL DEFAULT now(),
    definition_version        TEXT NOT NULL DEFAULT 'v1',
    status                    TEXT NOT NULL DEFAULT 'running' CHECK (status IN (
                                  'running', 'committed', 'failed', 'erased'
                              )),
    watermark_cursor_snapshot JSONB,
    payload_hash              TEXT NOT NULL,
    created_at                timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_org_connector_observed
    ON public.connector_snapshot_runs(org_id, connector_id, observed_at DESC);

CREATE INDEX IF NOT EXISTS idx_snapshot_runs_provider_period
    ON public.connector_snapshot_runs(org_id, provider, period_start, period_end);

ALTER TABLE public.connector_snapshot_runs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_snapshot_runs_read_org ON public.connector_snapshot_runs;
CREATE POLICY connector_snapshot_runs_read_org ON public.connector_snapshot_runs
    FOR SELECT
    USING (
        org_id IN (
            SELECT org_id FROM public.org_memberships
            WHERE user_id = auth.uid()
        )
    );

REVOKE ALL ON public.connector_snapshot_runs FROM anon, authenticated, public;
GRANT SELECT ON public.connector_snapshot_runs TO authenticated;

-- ── 3. public.connector_snapshot_rows ───────────────────────────────────────
-- PII-minimized tabular state. `external_coordinate` is the provider's stable
-- identifier for the row (never a person's email/phone — the analytic base
-- REFUSES an email- or phone-shaped coordinate at staging, and refuses a
-- forbidden raw-PII key in the payload at any depth; an address is not
-- shape-detectable, so the provider must never use one as an identifier);
-- `normalized_payload_jsonb` holds only the fields the indicator definitions need.

CREATE TABLE IF NOT EXISTS public.connector_snapshot_rows (
    row_id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id                   UUID NOT NULL REFERENCES public.connector_snapshot_runs(run_id) ON DELETE CASCADE,
    org_id                   TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id             UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    provider                 TEXT NOT NULL CHECK (provider IN (
                                 'stripe', 'posthog', 'supabase_app', 'supabase_waitlist'
                             )),
    entity_kind              TEXT NOT NULL,
    external_coordinate      TEXT NOT NULL,
    effective_at             timestamptz NOT NULL,
    normalized_payload_jsonb JSONB NOT NULL DEFAULT '{}',
    expires_at               timestamptz,
    created_at               timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_snapshot_rows_run_coord
    ON public.connector_snapshot_rows(run_id, entity_kind, external_coordinate);

CREATE INDEX IF NOT EXISTS idx_snapshot_rows_org_coord
    ON public.connector_snapshot_rows(org_id, connector_id, external_coordinate);

CREATE INDEX IF NOT EXISTS idx_snapshot_rows_expires
    ON public.connector_snapshot_rows(expires_at)
    WHERE expires_at IS NOT NULL;

ALTER TABLE public.connector_snapshot_rows ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_snapshot_rows_read_org ON public.connector_snapshot_rows;
CREATE POLICY connector_snapshot_rows_read_org ON public.connector_snapshot_rows
    FOR SELECT
    USING (
        org_id IN (
            SELECT org_id FROM public.org_memberships
            WHERE user_id = auth.uid()
        )
    );

REVOKE ALL ON public.connector_snapshot_rows FROM anon, authenticated, public;
GRANT SELECT ON public.connector_snapshot_rows TO authenticated;

-- ── 4. public.connector_erasure_tombstones ──────────────────────────────────
-- Durable non-resurrecting erasure marker: any external_coordinate recorded
-- here MUST be refused/skipped on subsequent incremental polls, stale-cursor
-- replays, or full-state reconciliations (INTEGRATION-ARCHITECTURE.md §4).
-- The staging tables are NOT a rebuild authority, so this tombstone is what
-- keeps an erasure durable across a rebuild and a provider's own retry.

CREATE TABLE IF NOT EXISTS public.connector_erasure_tombstones (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id              TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    connector_id        UUID NOT NULL REFERENCES public.connectors(id) ON DELETE CASCADE,
    external_coordinate TEXT NOT NULL,
    reason              TEXT NOT NULL DEFAULT 'gdpr_erasure',
    erased_at           timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_erasure_tombstones_org_conn_coord
    ON public.connector_erasure_tombstones(org_id, connector_id, external_coordinate);

ALTER TABLE public.connector_erasure_tombstones ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS connector_erasure_tombstones_read_org ON public.connector_erasure_tombstones;
CREATE POLICY connector_erasure_tombstones_read_org ON public.connector_erasure_tombstones
    FOR SELECT
    USING (
        org_id IN (
            SELECT org_id FROM public.org_memberships
            WHERE user_id = auth.uid()
        )
    );

REVOKE ALL ON public.connector_erasure_tombstones FROM anon, authenticated, public;
GRANT SELECT ON public.connector_erasure_tombstones TO authenticated;
