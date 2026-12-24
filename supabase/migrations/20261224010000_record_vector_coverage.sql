-- ============================================================================
-- Migration 20261224010000: persisted dense-leg vector coverage contract (#13632)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- `#13610` made Postgres (`pgvector`) the dense leg's first source by default,
-- gated per label on `record_vector.coverage()` — whose verdict lived only in a
-- process-local dict (`_COVERAGE`). Every worker restart or deploy dropped that
-- verdict, creating a window where `mirror_required()` reverted to True and
-- re-accumulated graph `embedding` properties on labels whose vectors already
-- lived in Postgres (`#16052`: ~2,981 vectors crept back into `live-v4`).
--
-- This table persists substantive (`verified=True AND NOT trivial`) coverage
-- verdicts per `(org_id, graph_id, label)` so a cold worker hydrates the
-- contract in one scoped PK read before any write or dense search runs.
--
-- TENANCY & PRIVILEGES. Same fail-closed posture as `public.record_cursor`
-- (`20261116000001`): RLS enabled and FORCED, `authenticated` SELECT policy,
-- `service_role` ALL policy, and `tortoise_record_app` (NOBYPASSRLS) granted
-- `SELECT, INSERT, UPDATE` only — DELETE is withheld because a contract row is
-- never erased per-row; tenant erasure cascades via the composite graph FK.
--
-- Re-apply safe (`CREATE TABLE IF NOT EXISTS`, `REVOKE`/`GRANT`,
-- `DROP POLICY IF EXISTS` + `CREATE POLICY`).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.record_vector_coverage (
    org_id         text        NOT NULL,
    graph_id       text        NOT NULL,
    label          text        NOT NULL
                   CHECK (label IN ('point', 'operator', 'source', 'document', 'event', 'object', 'subject')),
    record_vectors bigint      NOT NULL CHECK (record_vectors >= 0),
    graph_vectors  bigint      NOT NULL CHECK (graph_vectors >= 0),
    trivial        boolean     NOT NULL DEFAULT false,
    reason         text        NOT NULL DEFAULT '',
    verified_at    timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id, label),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

COMMENT ON TABLE public.record_vector_coverage IS
    'Persisted dense-leg vector coverage verdicts (#13632): one row per verified (org_id, graph_id, label) so cold workers re-hydrate the write-stop and read contract without losing it across deploys (#16052). Only substantive (non-trivial) verdicts are persisted; DELETE is withheld from tortoise_record_app and cascades via the graph FK.';

ALTER TABLE public.record_vector_coverage ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.record_vector_coverage FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS record_vector_coverage_read_org ON public.record_vector_coverage;
CREATE POLICY record_vector_coverage_read_org ON public.record_vector_coverage
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

DROP POLICY IF EXISTS record_vector_coverage_service_role_all ON public.record_vector_coverage;
CREATE POLICY record_vector_coverage_service_role_all ON public.record_vector_coverage
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

REVOKE ALL ON public.record_vector_coverage FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.record_vector_coverage TO authenticated;
GRANT ALL ON public.record_vector_coverage TO service_role;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

-- The application role is NOBYPASSRLS and may SELECT/INSERT/UPDATE contract rows
-- under its tenant policy, but may NOT DELETE them per-row (matching
-- `public.record_cursor`; tenant erasure cascades via the graph FK).
GRANT SELECT, INSERT, UPDATE ON public.record_vector_coverage TO tortoise_record_app;

DROP POLICY IF EXISTS record_vector_coverage_app_tenant ON public.record_vector_coverage;
CREATE POLICY record_vector_coverage_app_tenant ON public.record_vector_coverage
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));
