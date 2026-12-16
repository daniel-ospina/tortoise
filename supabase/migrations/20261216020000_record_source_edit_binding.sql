-- #16378. Source/Session anonymous retry durability (Option C-2).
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

ALTER TABLE public.source_edit_binding ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.source_edit_binding FORCE ROW LEVEL SECURITY;
REVOKE ALL ON public.source_edit_binding FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.source_edit_binding TO tortoise_record_app;
DROP POLICY IF EXISTS source_edit_binding_app_tenant ON public.source_edit_binding;
CREATE POLICY source_edit_binding_app_tenant ON public.source_edit_binding
    FOR ALL TO tortoise_record_app
    USING (org_id = current_setting('app.current_org_id', true))
    WITH CHECK (org_id = current_setting('app.current_org_id', true));
