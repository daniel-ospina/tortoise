-- Private extraction work, scoped like capture_intake. Never serve model
-- intermediates through the Data API.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.extraction_checkpoints (
    org_id text NOT NULL,
    graph_id text NOT NULL,
    session_key text NOT NULL,
    owner_token text,
    expires_at double precision NOT NULL DEFAULT 0,
    progress jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY (org_id, graph_id, session_key),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);
ALTER TABLE public.extraction_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.extraction_checkpoints FORCE ROW LEVEL SECURITY;
REVOKE ALL ON public.extraction_checkpoints FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.extraction_checkpoints TO tortoise_record_app;
GRANT ALL ON public.extraction_checkpoints TO service_role;
DROP POLICY IF EXISTS extraction_checkpoints_app_tenant ON public.extraction_checkpoints;
CREATE POLICY extraction_checkpoints_app_tenant ON public.extraction_checkpoints
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

-- Standard record policies, without Data API grants. The app role receives
-- table privileges for the model intermediates above; service_role keeps the
-- family posture for backup and restore.
DROP POLICY IF EXISTS extraction_checkpoints_read_org ON public.extraction_checkpoints;
CREATE POLICY extraction_checkpoints_read_org ON public.extraction_checkpoints
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));
DROP POLICY IF EXISTS extraction_checkpoints_service_role_all ON public.extraction_checkpoints;
CREATE POLICY extraction_checkpoints_service_role_all ON public.extraction_checkpoints
    FOR ALL TO service_role USING (true) WITH CHECK (true);
