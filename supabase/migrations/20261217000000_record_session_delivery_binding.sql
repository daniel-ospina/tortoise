-- #16378. Session anonymous retry durability (Option C-2, Part of #16378).
-- Only metadata in this transaction. No validation scan or backfill.
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

-- A Session lifecycle delivery (SessionRecorded / SessionDeleted) is bound to
-- the session it was originally issued for and to its deterministic decision.
-- Retries may outlive the Session row and its agentSession Source, so this
-- table keeps both the per-delivery decision and the per-session position
-- evidence a later replay needs to avoid reviving a deleted Session or
-- mutating a replacement.
CREATE TABLE IF NOT EXISTS public.session_delivery_binding (
    org_id text NOT NULL,
    graph_id text NOT NULL,
    edit_key text NOT NULL,
    digest text NOT NULL,
    session_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('recorded', 'deleted')),
    seq bigint,
    applied boolean NOT NULL,
    -- Identity (not a standalone DEFAULT nextval) so record backups carry
    -- the sequence position: pg_dump --data-only emits setval for an owned
    -- identity sequence, keeping application order monotonic across restore.
    ordinal bigint GENERATED ALWAYS AS IDENTITY (
        SEQUENCE NAME public.session_delivery_binding_ordinal_seq
    ),
    PRIMARY KEY (org_id, graph_id, edit_key),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS session_delivery_binding_digest_idx
    ON public.session_delivery_binding (org_id, graph_id, digest);
CREATE INDEX IF NOT EXISTS session_delivery_binding_session_idx
    ON public.session_delivery_binding (org_id, graph_id, session_id, seq);

ALTER TABLE public.session_delivery_binding ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.session_delivery_binding FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS session_delivery_binding_read_org ON public.session_delivery_binding;
CREATE POLICY session_delivery_binding_read_org ON public.session_delivery_binding
    FOR SELECT TO authenticated
    USING (org_id = current_setting('app.current_org_id', true));
DROP POLICY IF EXISTS session_delivery_binding_service_role_all ON public.session_delivery_binding;
CREATE POLICY session_delivery_binding_service_role_all ON public.session_delivery_binding
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);
REVOKE ALL ON public.session_delivery_binding FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.session_delivery_binding TO authenticated;
GRANT ALL ON public.session_delivery_binding TO service_role;
REVOKE ALL ON SEQUENCE public.session_delivery_binding_ordinal_seq
    FROM PUBLIC, anon, authenticated;
-- record_backup restores with pg_restore --data-only, which replays the
-- identity sequence's setval(); setval requires UPDATE, not only USAGE/SELECT.
GRANT USAGE, SELECT, UPDATE ON SEQUENCE public.session_delivery_binding_ordinal_seq TO service_role;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

GRANT SELECT, INSERT ON public.session_delivery_binding TO tortoise_record_app;
GRANT USAGE, SELECT ON SEQUENCE public.session_delivery_binding_ordinal_seq
    TO tortoise_record_app;
DROP POLICY IF EXISTS session_delivery_binding_app_tenant ON public.session_delivery_binding;
CREATE POLICY session_delivery_binding_app_tenant ON public.session_delivery_binding
    FOR ALL TO tortoise_record_app
    USING (org_id = current_setting('app.current_org_id', true))
    WITH CHECK (org_id = current_setting('app.current_org_id', true));
