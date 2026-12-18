-- ============================================================================
-- Migration 20261218000000: record-backed capture intake queue (#14712)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- #14707 put the accepted capture intake row (`:CaptureIntake`) in the tenant's
-- FalkorDB graph — the derived hot cache. A documented recovery path
-- (`tortoise-rebuild`) replays the JOURNAL, which has no record of a
-- `:CaptureIntake` node, so every accepted-but-unprocessed turn was dropped
-- while the client had already pruned its spool copy on our 2xx.
--
-- `docs/architecture/STORAGE-ARCHITECTURE.md` §2.0 puts Postgres as the system
-- of record and FalkorDB as the derived cache. This table gives the intake
-- INDEX (pointer + fingerprint, never the turn's text — the body stays in the
-- staged file, §9.1) a durable record home. The queue state machine
-- (`queued` → `extracting` → `failed`, with lease reclaim and re-arm) is
-- maintained in this table by `tortoise.capture_intake.RecordIntakeStore`.
--
-- TENANCY. Same posture as the other record tables (#7968 / R6): RLS enabled
-- and FORCED, an `authenticated` read policy, a `service_role` policy for the
-- ops/backup path, and the application role's tenant policy (`tortoise_record_app`,
-- NOBYPASSRLS) reading `app.current_org_id` fail-closed via NULLIF so a missing
-- GUC matches no tenant instead of comparing a NULL. The primary key is
-- `(org_id, graph_id, item_id)` and the graph FK keeps every row inside a
-- tenant graph and cascades on erasure.
--
-- Re-apply safe (`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`,
-- `REVOKE`/`GRANT`, `DROP POLICY IF EXISTS`).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.capture_intake (
    org_id            text NOT NULL,
    graph_id          text NOT NULL,
    item_id           text NOT NULL CHECK (item_id <> ''),
    -- The resolved graph NAME the accepting request opened (nullable for a
    -- legacy envelope); the record tenant's graph is `graph_id` above.
    graph             text,
    session_id        text NOT NULL,
    staged_path       text NOT NULL,
    content_sha256    text NOT NULL,
    enqueued_at       double precision NOT NULL,
    attempts          integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    state             text NOT NULL DEFAULT 'queued'
                      CHECK (state IN ('queued', 'extracting', 'failed')),
    last_error        text,
    failed_at         double precision,
    rearms            integer NOT NULL DEFAULT 0 CHECK (rearms >= 0),
    claimed_at        double precision,
    next_attempt_at   double precision,
    last_rearmed_at   double precision,
    PRIMARY KEY (org_id, graph_id, item_id),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

COMMENT ON TABLE public.capture_intake IS
    'Durable capture intake queue (#14712): one row per accepted-but-unprocessed capture, keyed by (org_id, graph_id, item_id). Holds a staged-body pointer + content_sha256 fingerprint, never the turn text (STORAGE-ARCHITECTURE §2.0/§9.1).';

-- The claim path selects the oldest runnable queued row per tenant graph and
-- locks it with FOR UPDATE SKIP LOCKED; this partial index serves both the
-- predicate and the ordering.
CREATE INDEX IF NOT EXISTS capture_intake_claim_idx
    ON public.capture_intake (org_id, graph_id, enqueued_at, item_id)
    WHERE state = 'queued';

-- The re-arm pass selects eligible parked rows ordered by failed_at.
CREATE INDEX IF NOT EXISTS capture_intake_rearm_idx
    ON public.capture_intake (org_id, graph_id, failed_at, item_id)
    WHERE state = 'failed';

-- The 202's status_url reads the oldest row for one session.
CREATE INDEX IF NOT EXISTS capture_intake_session_idx
    ON public.capture_intake (org_id, graph_id, session_id, item_id);

ALTER TABLE public.capture_intake ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.capture_intake FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS capture_intake_read_org ON public.capture_intake;
CREATE POLICY capture_intake_read_org ON public.capture_intake
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

DROP POLICY IF EXISTS capture_intake_service_role_all ON public.capture_intake;
CREATE POLICY capture_intake_service_role_all ON public.capture_intake
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

REVOKE ALL ON public.capture_intake FROM PUBLIC, anon, authenticated;
-- The `capture_intake_read_org` policy above is FOR SELECT TO authenticated, so
-- the role needs the SELECT grant that every sibling record table carries; the
-- REVOKE above strips it from the default USAGE/SELECT posture.
GRANT SELECT ON public.capture_intake TO authenticated;
GRANT ALL ON public.capture_intake TO service_role;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

-- The application role is NOBYPASSRLS, so its read/write boundary is this
-- policy (BOTH clauses — USING gates reads and row-targeted writes; WITH CHECK
-- gates inserts and the new row image of updates).
GRANT SELECT, INSERT, UPDATE, DELETE ON public.capture_intake TO tortoise_record_app;

DROP POLICY IF EXISTS capture_intake_app_tenant ON public.capture_intake;
CREATE POLICY capture_intake_app_tenant ON public.capture_intake
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));
