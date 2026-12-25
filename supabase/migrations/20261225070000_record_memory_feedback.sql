-- ============================================================================
-- Migration 20261225070000: memory injection feedback loop (Phase 1 MVP, #17224)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Production memory injection (`GET /v1/context` digest + `POST /v1/context`
-- per-turn recall) had no production feedback signal. This migration adds the
-- two compact Postgres tables the zero-human-burden loop needs, plus the
-- 180-day retention purge helper.
--
-- PRIVACY & RETENTION (owner direction #17224#issuecomment-8034968004)
-- ===================================================================
-- 1. ZERO duplicated transcript prose: raw transcripts already live in the
--    customer's own graph record (`public.point` with `cache_tier='record_only'`
--    and `public.session_narrative`), covered by the graph FK cascade. These
--    tables store ONLY opaque IDs + closed-enum verdicts + retrieval/latency
--    metrics (~150 B/row). There is deliberately no rationale/prose column in
--    Phase 1 (opt-in encrypted 30-day debug rationales are out of scope here).
-- 2. 180-day TTL: `purge_memory_feedback_expired()` deletes compact telemetry
--    and judgement rows older than 180 days by default (service_role only —
--    this is a cross-tenant maintenance operation, never the RLS-bound app
--    role; run it from an offline scheduled job with a service/maintenance DSN).
-- 3. ERASURE: both tables carry
--    `FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id)
--     ON DELETE CASCADE`, and judgements also cascade from their injection
--    event, so a graph deletion OR an org deletion (organizations -> graphs)
--    erases every feedback row. Never written to FalkorDB (§2.0/§9.1).
--
-- Re-apply safe (`CREATE TABLE/INDEX IF NOT EXISTS`, idempotent
-- `ENABLE/FORCE ROW LEVEL SECURITY`, `DROP POLICY IF EXISTS` + `CREATE POLICY`,
-- `CREATE OR REPLACE FUNCTION`, `REVOKE`/`GRANT`).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

CREATE TABLE IF NOT EXISTS public.memory_injection_events (
    id bigint GENERATED ALWAYS AS IDENTITY (
        SEQUENCE NAME public.memory_injection_events_id_seq
    ) PRIMARY KEY,
    org_id          text NOT NULL,
    graph_id        text NOT NULL,
    session_id      text CHECK (session_id IS NULL
                                   OR (session_id ~ '^[A-Za-z0-9_.:-]+$'
                                       AND char_length(session_id) <= 256)),
    turn_index      integer CHECK (turn_index IS NULL
                                   OR (turn_index >= 0 AND turn_index <= 10000)),
    surface         text NOT NULL
                    CHECK (surface IN ('session_digest', 'turn_recall')),
    surfaced_ids    text[] NOT NULL DEFAULT '{}'::text[]
                    CHECK (coalesce(pg_catalog.array_length(surfaced_ids, 1), 0)
                           <= 500),
    strategy        text CHECK (strategy IS NULL
                                OR char_length(strategy) BETWEEN 1 AND 64),
    latency_ms      integer CHECK (latency_ms IS NULL OR latency_ms >= 0),
    degraded_reason text CHECK (degraded_reason IS NULL
                                OR degraded_reason IN ('timeout', 'assembly_error',
                                                       'breaker_open')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id)
        ON DELETE CASCADE
);

COMMENT ON TABLE public.memory_injection_events IS
    'Compact Tier-1 injection telemetry (#17224): opaque IDs + enums + metrics only, never transcript prose. 180-day TTL via purge_memory_feedback_expired(); cascades with public.graphs(org_id, id).';

CREATE INDEX IF NOT EXISTS memory_injection_events_session_idx
    ON public.memory_injection_events
       (org_id, graph_id, session_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS memory_injection_events_created_idx
    ON public.memory_injection_events (created_at);
CREATE INDEX IF NOT EXISTS memory_injection_events_surfaced_idx
    ON public.memory_injection_events USING GIN (surfaced_ids);

ALTER TABLE public.memory_injection_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memory_injection_events FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS memory_injection_events_read_org
    ON public.memory_injection_events;
CREATE POLICY memory_injection_events_read_org ON public.memory_injection_events
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

DROP POLICY IF EXISTS memory_injection_events_service_role_all
    ON public.memory_injection_events;
CREATE POLICY memory_injection_events_service_role_all ON public.memory_injection_events
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

REVOKE ALL ON public.memory_injection_events FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.memory_injection_events_id_seq
    FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.memory_injection_events TO authenticated;
GRANT ALL ON public.memory_injection_events TO service_role;
-- record_backup restores with pg_restore --data-only, which replays setval();
-- setval requires UPDATE on the identity sequence.
GRANT USAGE, SELECT, UPDATE ON SEQUENCE public.memory_injection_events_id_seq
    TO service_role;

CREATE TABLE IF NOT EXISTS public.memory_feedback_judgements (
    id bigint GENERATED ALWAYS AS IDENTITY (
        SEQUENCE NAME public.memory_feedback_judgements_id_seq
    ) PRIMARY KEY,
    event_id    bigint NOT NULL,
    org_id      text NOT NULL,
    graph_id    text NOT NULL,
    tier        text NOT NULL
                CHECK (tier IN ('tier1_implicit', 'tier2_judge')),
    verdict     text NOT NULL
                CHECK (verdict IN (
                    'traversed_positive', 'grounded_positive',
                    'post_empty_search_fn', 'silently_useful',
                    'irrelevant_noise', 'too_terse', 'stale',
                    'skipped_clear'
                )),
    miss_cause  text CHECK (miss_cause IS NULL OR miss_cause IN (
                    'lexical_gap', 'dense_gap', 'relevance_threshold',
                    'timeout_budget', 'space_filter', 'empty_injection',
                    'degraded_timeout', 'degraded_assembly',
                    'degraded_breaker'
                )),
    entity_id   text CHECK (entity_id IS NULL
                            OR char_length(entity_id) BETWEEN 1 AND 128),
    confidence  double precision CHECK (confidence IS NULL
                                        OR (confidence >= 0 AND confidence <= 1)),
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    FOREIGN KEY (org_id, event_id) REFERENCES public.memory_injection_events
        (org_id, id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, graph_id) REFERENCES public.graphs (org_id, id)
        ON DELETE CASCADE
);

COMMENT ON TABLE public.memory_feedback_judgements IS
    'Compact Tier-1/Tier-2 injection judgements (#17224): closed enums + opaque entity/event IDs + calibrated confidence only, never transcript prose. 180-day TTL; cascades with the injection event and public.graphs(org_id, id).';

-- Idempotent correlator/judge reruns: the same (event, tier, verdict, entity,
-- miss cause) is stored once.
CREATE UNIQUE INDEX IF NOT EXISTS memory_feedback_judgements_idem_idx
    ON public.memory_feedback_judgements
       (org_id, event_id, tier, verdict, coalesce(entity_id, ''),
        coalesce(miss_cause, ''));
-- One current Tier-2 verdict per event: a rerun replaces rather than accumulating
-- contradictory judge rows.
CREATE UNIQUE INDEX IF NOT EXISTS memory_feedback_judgements_tier2_once_idx
    ON public.memory_feedback_judgements (org_id, event_id)
    WHERE tier = 'tier2_judge';
CREATE INDEX IF NOT EXISTS memory_feedback_judgements_event_idx
    ON public.memory_feedback_judgements (org_id, event_id);
CREATE INDEX IF NOT EXISTS memory_feedback_judgements_created_idx
    ON public.memory_feedback_judgements (created_at);

ALTER TABLE public.memory_feedback_judgements ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memory_feedback_judgements FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS memory_feedback_judgements_read_org
    ON public.memory_feedback_judgements;
CREATE POLICY memory_feedback_judgements_read_org ON public.memory_feedback_judgements
    FOR SELECT TO authenticated
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

DROP POLICY IF EXISTS memory_feedback_judgements_service_role_all
    ON public.memory_feedback_judgements;
CREATE POLICY memory_feedback_judgements_service_role_all ON public.memory_feedback_judgements
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

REVOKE ALL ON public.memory_feedback_judgements FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.memory_feedback_judgements_id_seq
    FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.memory_feedback_judgements TO authenticated;
GRANT ALL ON public.memory_feedback_judgements TO service_role;
GRANT USAGE, SELECT, UPDATE ON SEQUENCE public.memory_feedback_judgements_id_seq
    TO service_role;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory_injection_events
    TO tortoise_record_app;
GRANT USAGE, SELECT ON SEQUENCE public.memory_injection_events_id_seq
    TO tortoise_record_app;
DROP POLICY IF EXISTS memory_injection_events_app_tenant
    ON public.memory_injection_events;
CREATE POLICY memory_injection_events_app_tenant ON public.memory_injection_events
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

GRANT SELECT, INSERT, UPDATE, DELETE ON public.memory_feedback_judgements
    TO tortoise_record_app;
GRANT USAGE, SELECT ON SEQUENCE public.memory_feedback_judgements_id_seq
    TO tortoise_record_app;
DROP POLICY IF EXISTS memory_feedback_judgements_app_tenant
    ON public.memory_feedback_judgements;
CREATE POLICY memory_feedback_judgements_app_tenant ON public.memory_feedback_judgements
    FOR ALL TO tortoise_record_app
    USING (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''))
    WITH CHECK (org_id = NULLIF(pg_catalog.current_setting('app.current_org_id', true), ''));

-- ----------------------------------------------------------------------------
-- 180-day retention purge helper (#17224#issuecomment-8034968004)
-- ----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.purge_memory_feedback_expired(
    p_retention_days integer DEFAULT 180
)
RETURNS TABLE (deleted_judgements bigint, deleted_events bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_days   integer := coalesce(p_retention_days, 180);
    v_cutoff timestamptz;
    v_j      bigint := 0;
    v_e      bigint := 0;
BEGIN
    IF v_days < 1 OR v_days > 3650 THEN
        RAISE EXCEPTION 'purge_memory_feedback_expired: retention days out of range (%)', v_days
            USING ERRCODE = '22023';
    END IF;
    v_cutoff := now() - pg_catalog.make_interval(days => v_days);
    -- Judgements first, then events: an event delete also cascades its
    -- judgements, and the counts below report each table's own TTL rows.
    DELETE FROM public.memory_feedback_judgements WHERE created_at < v_cutoff;
    GET DIAGNOSTICS v_j = ROW_COUNT;
    DELETE FROM public.memory_injection_events WHERE created_at < v_cutoff;
    GET DIAGNOSTICS v_e = ROW_COUNT;
    deleted_judgements := v_j;
    deleted_events := v_e;
    RETURN NEXT;
END $$;

COMMENT ON FUNCTION public.purge_memory_feedback_expired(integer) IS
    '180-day TTL purge for compact memory-feedback telemetry (#17224): deletes memory_feedback_judgements and memory_injection_events older than p_retention_days (default 180), returning the two deleted counts. SECURITY DEFINER; EXECUTE for service_role only (a cross-tenant maintenance operation, never the RLS-bound runtime role).';

REVOKE ALL ON FUNCTION public.purge_memory_feedback_expired(integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.purge_memory_feedback_expired(integer)
    TO service_role;
