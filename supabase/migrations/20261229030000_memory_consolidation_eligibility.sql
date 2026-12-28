-- ============================================================================
-- Migration 20261229030000: Durable eligibility anchor for memory-consolidation
-- graphs (#17644, #17645)
-- ----------------------------------------------------------------------------
-- #17644 requires the accountable overdue action to fire only after ONE FULL
-- DAILY WINDOW PAST DUE, and to work for an eligible graph that has NEVER been
-- scheduled (no schedule row yet). Without a durable eligibility clock, a
-- missing graph has no due_at to measure against, and a graph's
-- public.graphs.created_at is NOT a safe substitute: a graph can be created
-- long ago and only later become a tenant's DEFAULT graph via promotion —
-- anchoring on created_at would make it instantly "overdue" the moment it is
-- promoted.
--
-- This migration stores the instant the independent coverage roster first
-- observed a given (org_id, graph_id, graph_namespace) as ELIGIBLE:
--   public.memory_consolidation_eligibility
--     (org_id, graph_id) -> graph_namespace, first_seen_at
-- The first sighting inserts the anchor (ON CONFLICT (org_id, graph_id) DO
-- NOTHING, so concurrent first sightings and restarts preserve the original
-- instant). A newly promoted default has a NEW graph_id, so it gets a fresh
-- first_seen_at and is not overdue until a full window later. Old anchors for
-- demoted/removed graphs are ignored by the roster; no retroactive rewrite.
--
-- Overdue semantics (used by observation_window_report and enforced durably in
-- flag_memory_consolidation_overdue):
--   due_base = schedule.due_at when a valid schedule row exists,
--              else eligibility.first_seen_at (never scheduled);
--   overdue  <=> now >= due_base + window_seconds
--               and the latest window has no completed/observed/capped outcome
--               and no live lease.
--
-- Service-role only; the anchor is scheduling state, not a customer surface.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.memory_consolidation_eligibility (
    org_id           TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_id         TEXT NOT NULL REFERENCES public.graphs(id) ON DELETE CASCADE,
    graph_namespace  TEXT NOT NULL CHECK (graph_namespace <> ''),
    first_seen_at    timestamptz NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id)
);

ALTER TABLE public.memory_consolidation_eligibility ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS memory_consolidation_eligibility_service_role_all
    ON public.memory_consolidation_eligibility;
CREATE POLICY memory_consolidation_eligibility_service_role_all
    ON public.memory_consolidation_eligibility
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON TABLE public.memory_consolidation_eligibility
    FROM public, anon, authenticated;
GRANT ALL ON TABLE public.memory_consolidation_eligibility TO service_role;

CREATE OR REPLACE FUNCTION public.anchor_memory_consolidation_eligibility(
    p_org_id TEXT,
    p_graph_id TEXT,
    p_graph_namespace TEXT,
    p_now timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_eligibility%ROWTYPE;
    v_now timestamptz := COALESCE(p_now, now());
    v_inserted INTEGER := 0;
BEGIN
    IF p_org_id IS NULL OR btrim(p_org_id) = '' THEN
        RETURN jsonb_build_object('anchored', false, 'reason', 'missing_org_id');
    END IF;
    IF p_graph_id IS NULL OR btrim(p_graph_id) = '' THEN
        RETURN jsonb_build_object('anchored', false, 'reason', 'missing_graph_id');
    END IF;
    IF p_graph_namespace IS NULL OR btrim(p_graph_namespace) = '' THEN
        RETURN jsonb_build_object('anchored', false, 'reason', 'missing_graph_namespace');
    END IF;

    INSERT INTO public.memory_consolidation_eligibility
        (org_id, graph_id, graph_namespace, first_seen_at, updated_at)
    VALUES (p_org_id, p_graph_id, p_graph_namespace, v_now, v_now)
    ON CONFLICT (org_id, graph_id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    SELECT * INTO v_row
      FROM public.memory_consolidation_eligibility
     WHERE org_id = p_org_id AND graph_id = p_graph_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('anchored', false, 'reason', 'unsupported');
    END IF;
    IF v_row.graph_namespace IS DISTINCT FROM p_graph_namespace THEN
        RETURN jsonb_build_object(
            'anchored', false,
            'reason', 'identity_mismatch',
            'first_seen_at', v_row.first_seen_at,
            'stored_graph_namespace', v_row.graph_namespace
        );
    END IF;

    RETURN jsonb_build_object(
        'anchored', true,
        'created', v_inserted = 1,
        'first_seen_at', v_row.first_seen_at,
        'graph_namespace', v_row.graph_namespace
    );
END;
$$;

REVOKE ALL ON FUNCTION public.anchor_memory_consolidation_eligibility(
    TEXT, TEXT, TEXT, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.anchor_memory_consolidation_eligibility(
    TEXT, TEXT, TEXT, timestamptz
) TO service_role;
