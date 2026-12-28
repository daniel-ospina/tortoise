-- ============================================================================
-- Migration 20261229000000: Durable memory-consolidation schedule and fenced
-- expiring per-graph claims (#17642, #16956)
-- ----------------------------------------------------------------------------
-- The hosted memory-consolidation worker used to arm a loop that slept first
-- for a full interval (86400 s by default). Production deploys/restarts every
-- 1-3 h, so the sleep reset before it ever completed: overnight consolidation
-- never ran (#16956 comment 8077339370, reproduced at 20 sequential 4320 s
-- lifetimes -> 0 attempts).
--
-- Owner decision (28 Dec, #16956 comment 8157126750, option A): persist a
-- per-tenant, per-graph checkpoint in Postgres with an expiring claim per
-- eligible tenant and graph; reject completion by a replaced worker; coalesce
-- missed windows; retry interrupted work; record scheduling outcomes
-- separately from applied changes.
--
-- This migration adds ONLY the control-plane schedule state, keyed by
-- (org_id, graph_id) where graph_id is the stable public.graphs.id:
--   * graph_namespace is stored so a graph-identity change (default-graph
--     promotion) is rejected rather than silently observing the wrong graph;
--   * due_at / window_seconds drive the daily window and coalescing;
--   * claim_token + lease_expires_at are the expiring claim and fence;
--   * attempts / coalesced_windows / last_outcome / last_completed_at /
--     last_applied record the scheduling outcome separately from graph state.
--
-- It deliberately does NOT reuse the connector source lease table
-- (public.connector_logical_source_state, 20261224020000): that lease is
-- connector-sync-scoped and carries revision allocation semantics. The shape
-- below mirrors its service-role-only grants, deterministic p_now clock and
-- stale-token refusal.
--
-- Grants: service_role only. No anon/authenticated read or write; the schedule
-- is not a customer-facing surface.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.memory_consolidation_schedule (
    org_id              TEXT NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    graph_id            TEXT NOT NULL REFERENCES public.graphs(id) ON DELETE CASCADE,
    graph_namespace     TEXT NOT NULL CHECK (graph_namespace <> ''),
    due_at              timestamptz NOT NULL,
    window_seconds      INTEGER NOT NULL DEFAULT 86400
                        CHECK (window_seconds BETWEEN 60 AND 2678400),
    claim_token         TEXT,
    claimed_by          TEXT,
    lease_expires_at    timestamptz,
    attempts            INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    coalesced_windows   INTEGER NOT NULL DEFAULT 0 CHECK (coalesced_windows >= 0),
    last_outcome        TEXT CHECK (last_outcome IS NULL OR last_outcome IN (
                            'completed_empty',
                            'completed_observed',
                            'capped',
                            'failed',
                            'unavailable',
                            'identity_changed',
                            'skipped'
                        )),
    last_outcome_at     timestamptz,
    last_error_class    TEXT,
    last_attempt_at     timestamptz,
    last_completed_at   timestamptz,
    last_applied        BOOLEAN NOT NULL DEFAULT false,
    overdue_flagged_at  timestamptz,
    overdue_owner       TEXT,
    overdue_count       INTEGER NOT NULL DEFAULT 0 CHECK (overdue_count >= 0),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id)
);

CREATE INDEX IF NOT EXISTS idx_memory_consolidation_schedule_due
    ON public.memory_consolidation_schedule (due_at);

ALTER TABLE public.memory_consolidation_schedule ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS memory_consolidation_schedule_service_role_all
    ON public.memory_consolidation_schedule;
CREATE POLICY memory_consolidation_schedule_service_role_all
    ON public.memory_consolidation_schedule
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON TABLE public.memory_consolidation_schedule
    FROM public, anon, authenticated;
GRANT ALL ON TABLE public.memory_consolidation_schedule TO service_role;

-- ----------------------------------------------------------------------------
-- claim_memory_consolidation_window
-- ----------------------------------------------------------------------------
-- Upserts the (org_id, graph_id) row on first sight with due_at = p_now (a new
-- eligible graph is due immediately, which is what makes the startup check
-- observe it rather than sleep a day), then takes the expiring claim iff:
--   * the graph is listed for this org (active, not deleted) and the stored
--     graph_namespace equals p_graph_namespace;
--   * no live lease (lease_expires_at > p_now) is held by another worker;
--   * due_at <= p_now.
-- A graph due several windows late is claimed ONCE; coalesced_windows reports
-- how many whole windows elapsed past due_at, and completion sets the next due
-- at p_now + window (no backlog storm).
-- NULL p_now defaults to now(); callers in tests pass a deterministic instant.
CREATE OR REPLACE FUNCTION public.claim_memory_consolidation_window(
    p_org_id TEXT,
    p_graph_id TEXT,
    p_graph_namespace TEXT,
    p_worker_id TEXT,
    p_claim_token TEXT,
    p_ttl_seconds INTEGER DEFAULT 300,
    p_window_seconds INTEGER DEFAULT 86400,
    p_now timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_schedule%ROWTYPE;
    v_now timestamptz := COALESCE(p_now, now());
    v_coalesced INTEGER := 0;
    v_lease_expires timestamptz;
    v_listed_namespace TEXT;
BEGIN
    IF p_org_id IS NULL OR btrim(p_org_id) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_org_id');
    END IF;
    IF p_graph_id IS NULL OR btrim(p_graph_id) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_graph_id');
    END IF;
    IF p_graph_namespace IS NULL OR btrim(p_graph_namespace) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_graph_namespace');
    END IF;
    IF p_worker_id IS NULL OR btrim(p_worker_id) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_worker_id');
    END IF;
    IF p_claim_token IS NULL OR btrim(p_claim_token) = '' THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'missing_claim_token');
    END IF;
    IF p_ttl_seconds IS NULL OR p_ttl_seconds < 1 OR p_ttl_seconds > 3600 THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'invalid_ttl_seconds');
    END IF;
    IF p_window_seconds IS NULL OR p_window_seconds < 60 OR p_window_seconds > 2678400 THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'invalid_window_seconds');
    END IF;

    -- Identity revalidation at claim time: the graph must still belong to this
    -- org, be listed/active, and carry the stated namespace. A deleted or
    -- promoted-away graph is not claimed under its old identity or namespace.
    SELECT g.namespace
      INTO v_listed_namespace
      FROM public.graphs g
     WHERE g.id = p_graph_id
       AND g.org_id = p_org_id
       AND g.status = 'active'
       AND g.deleted_at IS NULL;

    IF v_listed_namespace IS NULL THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'graph_unlisted');
    END IF;

    IF v_listed_namespace <> p_graph_namespace THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'identity_mismatch',
            'listed_graph_namespace', v_listed_namespace
        );
    END IF;

    INSERT INTO public.memory_consolidation_schedule
        (org_id, graph_id, graph_namespace, due_at, window_seconds, updated_at)
    VALUES
        (p_org_id, p_graph_id, p_graph_namespace, v_now, p_window_seconds, v_now)
    ON CONFLICT (org_id, graph_id) DO NOTHING;

    -- Serialize every claim/completion on the row (FOR UPDATE): two workers
    -- racing for the same graph cannot both observe `due` and both claim.
    SELECT * INTO v_row
      FROM public.memory_consolidation_schedule
     WHERE org_id = p_org_id AND graph_id = p_graph_id
       FOR UPDATE;

    IF v_row.graph_namespace <> p_graph_namespace THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'identity_mismatch',
            'stored_graph_namespace', v_row.graph_namespace
        );
    END IF;

    IF v_row.lease_expires_at IS NOT NULL AND v_row.lease_expires_at > v_now THEN
        IF v_row.claim_token = p_claim_token THEN
            -- Same worker renewing its live claim (long-running pass): extend
            -- the lease without consuming an attempt or changing the fence.
            v_lease_expires := v_now + make_interval(secs => p_ttl_seconds);
            UPDATE public.memory_consolidation_schedule
               SET lease_expires_at = v_lease_expires,
                   window_seconds = p_window_seconds,
                   updated_at = v_now
             WHERE org_id = p_org_id AND graph_id = p_graph_id
             RETURNING * INTO v_row;
            RETURN jsonb_build_object(
                'claimed', true,
                'renewed', true,
                'reason', 'renewed',
                'claim_token', v_row.claim_token,
                'lease_expires_at', v_row.lease_expires_at,
                'due_at', v_row.due_at,
                'coalesced_windows', v_row.coalesced_windows,
                'attempt', v_row.attempts,
                'graph_namespace', v_row.graph_namespace
            );
        END IF;
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'lease_held',
            'lease_expires_at', v_row.lease_expires_at,
            'claimed_by', v_row.claimed_by
        );
    END IF;

    IF v_row.due_at > v_now THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'not_due',
            'due_at', v_row.due_at
        );
    END IF;

    v_coalesced := LEAST(
        1000000,
        GREATEST(
            0,
            FLOOR(EXTRACT(EPOCH FROM (v_now - v_row.due_at)) / p_window_seconds)::INTEGER
        )
    );
    v_lease_expires := v_now + make_interval(secs => p_ttl_seconds);

    UPDATE public.memory_consolidation_schedule
       SET claim_token = p_claim_token,
           claimed_by = p_worker_id,
           lease_expires_at = v_lease_expires,
           attempts = attempts + 1,
           coalesced_windows = v_coalesced,
           window_seconds = p_window_seconds,
           last_attempt_at = v_now,
           updated_at = v_now
     WHERE org_id = p_org_id AND graph_id = p_graph_id
     RETURNING * INTO v_row;

    RETURN jsonb_build_object(
        'claimed', true,
        'reason', 'claimed',
        'claim_token', v_row.claim_token,
        'lease_expires_at', v_row.lease_expires_at,
        'due_at', v_row.due_at,
        'coalesced_windows', v_row.coalesced_windows,
        'attempt', v_row.attempts,
        'graph_namespace', v_row.graph_namespace
    );
END;
$$;

-- ----------------------------------------------------------------------------
-- complete_memory_consolidation_window
-- ----------------------------------------------------------------------------
-- Fenced completion: accepted ONLY while p_claim_token is the row's current
-- claim token. Once a lease expires and another worker claims, the previous
-- token is stale and its completion is refused (`stale_claim`) with no row
-- change. Graph-identity mismatch (stored namespace != p_graph_namespace) also
-- refuses and clears the claim so the row is not left leased.
--
-- On success the claim is cleared and:
--   * due_at = p_now + COALESCE(p_retry_seconds, p_window_seconds);
--   * last_outcome = p_outcome, last_outcome_at = p_now;
--   * last_applied = p_applied (scheduling outcome recorded separately from
--     applied graph changes; observation always passes false);
--   * attempts resets to 0 only for a scheduling pass that completed
--     (`completed_empty`, `completed_observed`, `capped`), so failures and
--     unavailability keep counting toward caller-side backoff;
--   * last_completed_at advances only for completed_empty/completed_observed
--     (a failure/cap must not be readable as a successful completed pass).
CREATE OR REPLACE FUNCTION public.complete_memory_consolidation_window(
    p_org_id TEXT,
    p_graph_id TEXT,
    p_graph_namespace TEXT,
    p_claim_token TEXT,
    p_outcome TEXT,
    p_error_class TEXT DEFAULT NULL,
    p_window_seconds INTEGER DEFAULT 86400,
    p_retry_seconds INTEGER DEFAULT NULL,
    p_applied BOOLEAN DEFAULT false,
    p_now timestamptz DEFAULT now()
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_schedule%ROWTYPE;
    v_now timestamptz := COALESCE(p_now, now());
    v_retry_seconds INTEGER;
    v_next_due timestamptz;
BEGIN
    IF p_org_id IS NULL OR btrim(p_org_id) = '' THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'missing_org_id');
    END IF;
    IF p_graph_id IS NULL OR btrim(p_graph_id) = '' THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'missing_graph_id');
    END IF;
    IF p_graph_namespace IS NULL OR btrim(p_graph_namespace) = '' THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'missing_graph_namespace');
    END IF;
    IF p_claim_token IS NULL OR btrim(p_claim_token) = '' THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'missing_claim_token');
    END IF;
    IF p_outcome IS NULL OR p_outcome NOT IN (
        'completed_empty',
        'completed_observed',
        'capped',
        'failed',
        'unavailable',
        'identity_changed',
        'skipped'
    ) THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'invalid_outcome');
    END IF;
    IF p_window_seconds IS NULL OR p_window_seconds < 60 OR p_window_seconds > 2678400 THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'invalid_window_seconds');
    END IF;
    IF p_retry_seconds IS NOT NULL
       AND (p_retry_seconds < 1 OR p_retry_seconds > 2678400) THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'invalid_retry_seconds');
    END IF;

    SELECT * INTO v_row
      FROM public.memory_consolidation_schedule
     WHERE org_id = p_org_id AND graph_id = p_graph_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'not_claimed');
    END IF;

    IF v_row.claim_token IS NULL OR v_row.claim_token <> p_claim_token THEN
        RETURN jsonb_build_object(
            'completed', false,
            'reason', 'stale_claim',
            'outcome_ignored', true
        );
    END IF;

    IF v_row.graph_namespace <> p_graph_namespace THEN
        UPDATE public.memory_consolidation_schedule
           SET claim_token = NULL,
               claimed_by = NULL,
               lease_expires_at = NULL,
               updated_at = v_now
         WHERE org_id = p_org_id AND graph_id = p_graph_id;
        RETURN jsonb_build_object('completed', false, 'reason', 'identity_mismatch');
    END IF;

    v_retry_seconds := COALESCE(p_retry_seconds, p_window_seconds);
    v_next_due := v_now + make_interval(secs => v_retry_seconds);

    UPDATE public.memory_consolidation_schedule
       SET claim_token = NULL,
           claimed_by = NULL,
           lease_expires_at = NULL,
           due_at = v_next_due,
           window_seconds = p_window_seconds,
           last_outcome = p_outcome,
           last_outcome_at = v_now,
           last_error_class = p_error_class,
           last_applied = COALESCE(p_applied, false),
           attempts = CASE
               WHEN p_outcome IN ('completed_empty', 'completed_observed', 'capped')
                   THEN 0
               ELSE attempts
           END,
           last_completed_at = CASE
               WHEN p_outcome IN ('completed_empty', 'completed_observed')
                   THEN v_now
               ELSE last_completed_at
           END,
           updated_at = v_now
     WHERE org_id = p_org_id AND graph_id = p_graph_id
     RETURNING * INTO v_row;

    RETURN jsonb_build_object(
        'completed', true,
        'outcome', v_row.last_outcome,
        'next_due_at', v_row.due_at,
        'attempts', v_row.attempts,
        'last_completed_at', v_row.last_completed_at,
        'applied', v_row.last_applied
    );
END;
$$;

REVOKE ALL ON FUNCTION public.claim_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, timestamptz
) TO service_role;

REVOKE ALL ON FUNCTION public.complete_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN, timestamptz
) TO service_role;
