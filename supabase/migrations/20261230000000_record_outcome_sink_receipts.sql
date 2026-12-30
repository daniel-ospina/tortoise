-- Migration 20261230000000: dedicated append-only Postgres table for talking-point
-- outcome receipts (#17571, Option B-tx).
--
-- Keeps durable receipt evidence separate from the mutable `public.event`
-- projection table (`docs/architecture/STORAGE-ARCHITECTURE.md`) and shares a
-- single table-aware trigger function `public.record_table_is_append_only()`
-- across `public.journal_event` and `public.outcome_sink_receipts`.
--
-- Re-apply safe: IF NOT EXISTS / CREATE OR REPLACE / DROP POLICY IF EXISTS /
-- REVOKE ALL before GRANT SELECT, INSERT for `tortoise_record_app`.

SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.outcome_sink_receipts (
    org_id text NOT NULL,
    graph_id text NOT NULL,
    receipt_id text NOT NULL,
    metrics_window text NOT NULL CHECK (metrics_window IN ('24h', '72h', '7d')),
    event_id text NOT NULL CHECK (event_id ~ '^outcome_receipt_[0-9a-f]{24}$'),
    schema_version text NOT NULL CHECK (schema_version = 'dmeer.outcome_sink.v1'),
    payload_json jsonb NOT NULL CHECK (jsonb_typeof(payload_json) = 'object'),
    cache_fold_disclosure jsonb CHECK (cache_fold_disclosure IS NULL OR jsonb_typeof(cache_fold_disclosure) = 'object'),
    commit_attempt_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id, receipt_id, metrics_window),
    UNIQUE (org_id, graph_id, event_id),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

CREATE OR REPLACE FUNCTION public.record_table_is_append_only()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('app.record_journal_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '%.% is append-only: % is refused (a tenant erasure sets app.record_journal_purge=on)', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP;
END $$;

CREATE OR REPLACE TRIGGER trg_journal_event_append_only
    BEFORE UPDATE OR DELETE ON public.journal_event
    FOR EACH ROW EXECUTE FUNCTION public.record_table_is_append_only();

CREATE OR REPLACE TRIGGER trg_outcome_sink_receipts_append_only
    BEFORE UPDATE OR DELETE ON public.outcome_sink_receipts
    FOR EACH ROW EXECUTE FUNCTION public.record_table_is_append_only();

ALTER TABLE public.outcome_sink_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.outcome_sink_receipts FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS outcome_sink_receipts_read_org ON public.outcome_sink_receipts;
CREATE POLICY outcome_sink_receipts_read_org ON public.outcome_sink_receipts
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

DROP POLICY IF EXISTS outcome_sink_receipts_service_role_all ON public.outcome_sink_receipts;
CREATE POLICY outcome_sink_receipts_service_role_all ON public.outcome_sink_receipts
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

REVOKE ALL ON public.outcome_sink_receipts FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.outcome_sink_receipts TO authenticated;
GRANT ALL ON public.outcome_sink_receipts TO service_role;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

REVOKE ALL ON public.outcome_sink_receipts FROM tortoise_record_app;
GRANT SELECT, INSERT ON public.outcome_sink_receipts TO tortoise_record_app;
DROP POLICY IF EXISTS outcome_sink_receipts_app_tenant ON public.outcome_sink_receipts;
CREATE POLICY outcome_sink_receipts_app_tenant ON public.outcome_sink_receipts
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));
