-- #16378. Source anonymous retry durability (Option C-2).
-- Only metadata in this transaction. No validation scan or backfill.
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

-- An edit can outlive its Source. A NULL owner records an ambiguous or
-- missing target. Never cascade this decision on Source deletion or issue
-- journal positions to legacy, unpositioned writers.
CREATE TABLE IF NOT EXISTS public.source_edit_binding (
    org_id text NOT NULL,
    graph_id text NOT NULL,
    edit_key text NOT NULL,
    digest text NOT NULL,
    owner_id text,
    PRIMARY KEY (org_id, graph_id, edit_key),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

-- New, empty table only. Unpositioned replay may read a numbered edit.
CREATE INDEX IF NOT EXISTS source_edit_binding_digest_idx
    ON public.source_edit_binding (org_id, graph_id, digest);
CREATE INDEX IF NOT EXISTS source_edit_binding_owner_idx
    ON public.source_edit_binding (org_id, graph_id, owner_id);

-- Same tenancy posture as every other record table (#7968 / #9554):
-- RLS enabled, an `authenticated` read policy on `app.current_org_id`, a
-- `service_role` policy for the write/backup path, and an app-role policy with
-- BOTH `USING` and `WITH CHECK` so the hosted application path
-- (`tortoise_record_app`, NOBYPASSRLS) is scoped to the GUC tenant.
ALTER TABLE public.source_edit_binding ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.source_edit_binding FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS source_edit_binding_read_org ON public.source_edit_binding;
CREATE POLICY source_edit_binding_read_org ON public.source_edit_binding
    FOR SELECT TO authenticated
    USING (org_id = current_setting('app.current_org_id', true));

DROP POLICY IF EXISTS source_edit_binding_service_role_all ON public.source_edit_binding;
CREATE POLICY source_edit_binding_service_role_all ON public.source_edit_binding
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS source_edit_binding_app_tenant ON public.source_edit_binding;
CREATE POLICY source_edit_binding_app_tenant ON public.source_edit_binding
    FOR ALL TO tortoise_record_app
    USING (org_id = current_setting('app.current_org_id', true))
    WITH CHECK (org_id = current_setting('app.current_org_id', true));

-- `authenticated` is SELECT-only: every write goes through the single write
-- path (#7951, Interface C). RLS is the tenancy boundary; the grant is the
-- second lock on the same door. `service_role` is deliberately NOT revoked so
-- `pg_dump`/`pg_restore` under the documented backup DSN keeps its privileges.
REVOKE ALL ON public.source_edit_binding FROM anon, authenticated, public;
GRANT SELECT ON public.source_edit_binding TO authenticated;
GRANT SELECT, INSERT ON public.source_edit_binding TO tortoise_record_app;
