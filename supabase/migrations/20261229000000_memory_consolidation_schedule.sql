-- ============================================================================
-- Migration 20261229000000: Durable memory-consolidation schedule and fenced
-- expiring per-graph claims (#17642, #16956; renewal/eligibility hardening #17645)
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
--   * claim_token + claimed_by + lease_expires_at are the expiring claim, its
--     owner and its fence;
--   * attempts / coalesced_windows / last_outcome / last_completed_at /
--     last_applied record the scheduling outcome separately from graph state.
--
-- Coherent claim lifecycle (#17645 review):
--   * Every RPC locks in the SAME order as promote_default_graph:
--     nondeleted organization FOR SHARE -> active nondeleted DEFAULT graph
--     FOR SHARE -> schedule row FOR UPDATE. Locking the organization first
--     serializes against promotion (which takes organizations FOR UPDATE then
--     graphs FOR UPDATE) and prevents the FK-key-share deadlock (40P01) that
--     graph-first locking produced on first insert.
--   * Production calls pass no clock: p_now is NULL and each RPC samples
--     clock_timestamp() AFTER all potentially blocking locks (including the
--     schedule row FOR UPDATE and a first-insert ON CONFLICT wait), so a
--     lease acquired/renewed/completed after a lock wait is judged against
--     the post-wait instant rather than transaction start (now()). A non-NULL
--     p_now is an explicit deterministic test-only override.
--   * CLAIM (p_renew_only=false) is acquisition only: it requires the
--     organization and graph to be active and nondeleted and the graph to be
--     the org's DEFAULT with the stated namespace, creates the row on first
--     sight (INSERT ON CONFLICT DO NOTHING, due immediately at the fresh
--     post-lock instant), refuses a live lease (`lease_held`, even for the
--     same token), coalesces windows and starts a new attempt.
--   * RENEWAL (p_renew_only=true) extends ONLY an existing, live claim held
--     by the SAME token AND owner for the SAME identity/eligibility and an
--     UNEXPIRED lease judged after the row lock. It never creates a row and
--     never acquires work: a completed, superseded, expired or demoted worker
--     cannot reacquire or extend its old claim.
--   * COMPLETION is fenced on the current claim token AND an unexpired lease
--     (judged after all locks) AND current organization/graph eligibility, so
--     an expired/completed/superseded/replaced worker can never record an
--     outcome.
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
-- p_renew_only=false (default): ACQUISITION.
--   * validates the graph is an active, nondeleted DEFAULT graph for the org
--     with the stated namespace (FOR SHARE serializes against promotion and
--     the trigger that resets eligibility on transitions);
--   * creates the row on first sight (due_at = p_now) with ON CONFLICT DO
--     NOTHING, then locks it FOR UPDATE;
--   * live lease (any token, including the same token) -> lease_held;
--   * due_at > p_now -> not_due;
--   * otherwise takes the claim, increments attempts, records coalesced
--     windows and lease expiry = p_now + ttl.
-- p_renew_only=true: RENEWAL ONLY of a live existing claim.
--   * NO row creation and NO acquisition;
--   * requires the same live token, same owner (worker_id), same identity
--     (graph_namespace) and an UNEXPIRED lease (lease_expires_at > p_now);
--   * extends lease_expires_at = p_now + ttl without consuming an attempt.
-- NULL p_now defaults to now(); callers pass deterministic instants in tests.
CREATE OR REPLACE FUNCTION public.claim_memory_consolidation_window(
    p_org_id TEXT,
    p_graph_id TEXT,
    p_graph_namespace TEXT,
    p_worker_id TEXT,
    p_claim_token TEXT,
    p_ttl_seconds INTEGER DEFAULT 300,
    p_window_seconds INTEGER DEFAULT 86400,
    p_now timestamptz DEFAULT NULL,
    p_renew_only BOOLEAN DEFAULT false
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_schedule%ROWTYPE;
    v_now timestamptz;
    v_coalesced INTEGER := 0;
    v_lease_expires timestamptz;
    v_listed_namespace TEXT;
    v_inserted INTEGER := 0;
    v_renew_only BOOLEAN := COALESCE(p_renew_only, false);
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

    -- Lock order: organizations -> graphs -> schedule row (same as
    -- promote_default_graph). A soft-deleted organization is not eligible;
    -- FOR SHARE on the nondeleted organization blocks a concurrent promotion
    -- before any graph/row lock is taken (no graph->org deadlock on FK insert).
    PERFORM 1
       FROM public.organizations o
      WHERE o.id = p_org_id
        AND o.deleted_at IS NULL
        FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'graph_unlisted');
    END IF;

    -- Current eligibility + identity, locked FOR SHARE to serialize with a
    -- concurrent promotion (which locks the organization FOR UPDATE then the
    -- graph row, and whose trigger resets eligibility state on transitions).
    SELECT g.namespace
      INTO v_listed_namespace
      FROM public.graphs g
     WHERE g.id = p_graph_id
       AND g.org_id = p_org_id
       AND g.kind = 'default'
       AND g.status = 'active'
       AND g.deleted_at IS NULL
       FOR SHARE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('claimed', false, 'reason', 'graph_unlisted');
    END IF;
    IF v_listed_namespace IS DISTINCT FROM p_graph_namespace THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'identity_mismatch',
            'listed_graph_namespace', v_listed_namespace
        );
    END IF;

    IF v_renew_only THEN
        -- Renewal-only: no acquisition, no schedule creation.
        SELECT * INTO v_row
          FROM public.memory_consolidation_schedule
         WHERE org_id = p_org_id AND graph_id = p_graph_id
           FOR UPDATE;
        IF NOT FOUND THEN
            RETURN jsonb_build_object(
                'claimed', false, 'renewed', false, 'reason', 'not_claimed');
        END IF;
        -- Sample AFTER the row lock: a renewal that waited past the lease
        -- expiry must be judged at the post-wait instant and refused.
        v_now := COALESCE(p_now, clock_timestamp());
        IF v_row.graph_namespace IS DISTINCT FROM p_graph_namespace THEN
            RETURN jsonb_build_object(
                'claimed', false, 'renewed', false,
                'reason', 'identity_mismatch',
                'stored_graph_namespace', v_row.graph_namespace);
        END IF;
        IF v_row.claim_token IS NULL
           OR v_row.claim_token IS DISTINCT FROM p_claim_token
           OR v_row.claimed_by IS NULL
           OR v_row.claimed_by IS DISTINCT FROM p_worker_id THEN
            RETURN jsonb_build_object(
                'claimed', false, 'renewed', false, 'reason', 'stale_claim');
        END IF;
        IF v_row.lease_expires_at IS NULL
           OR v_row.lease_expires_at <= v_now THEN
            RETURN jsonb_build_object(
                'claimed', false, 'renewed', false,
                'reason', 'lease_expired',
                'lease_expires_at', v_row.lease_expires_at);
        END IF;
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

    -- Acquisition path. Create the row on first sight (concurrent first
    -- claims coalesce via ON CONFLICT DO NOTHING — no 23505; this INSERT may
    -- WAIT on a competing uncommitted first insert), then serialize every
    -- claim/completion on the row (FOR UPDATE). due_at placeholder is replaced
    -- with the fresh post-lock clock for a newly inserted row below.
    INSERT INTO public.memory_consolidation_schedule
        (org_id, graph_id, graph_namespace, due_at, window_seconds, updated_at)
    VALUES
        (p_org_id, p_graph_id, p_graph_namespace,
         COALESCE(p_now, clock_timestamp()), p_window_seconds,
         COALESCE(p_now, clock_timestamp()))
    ON CONFLICT (org_id, graph_id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    SELECT * INTO v_row
      FROM public.memory_consolidation_schedule
     WHERE org_id = p_org_id AND graph_id = p_graph_id
       FOR UPDATE;

    -- Sample ONLY after the insert wait + row lock: a lease whose clock was
    -- sampled before a wait could already be expired at return, and a fresh
    -- first lease must start from the post-lock instant.
    v_now := COALESCE(p_now, clock_timestamp());

    IF v_row.graph_namespace IS DISTINCT FROM p_graph_namespace THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'identity_mismatch',
            'stored_graph_namespace', v_row.graph_namespace
        );
    END IF;

    -- Acquisition never renews: a live lease (even held by the same token)
    -- is refused; renewal goes through p_renew_only=true only.
    IF v_row.lease_expires_at IS NOT NULL AND v_row.lease_expires_at > v_now THEN
        RETURN jsonb_build_object(
            'claimed', false,
            'reason', 'lease_held',
            'lease_expires_at', v_row.lease_expires_at,
            'claimed_by', v_row.claimed_by
        );
    END IF;

    IF v_inserted = 1 THEN
        -- First sight: due immediately at the fresh post-lock instant.
        v_row.due_at := v_now;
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
       SET due_at = CASE WHEN v_inserted = 1 THEN v_now ELSE due_at END,
           claim_token = p_claim_token,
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
-- Fenced completion: accepted ONLY while
--   * the graph is still an active nondeleted DEFAULT graph with the stated
--     namespace (current eligibility; checked FOR SHARE before the row lock);
--   * p_claim_token is the row's current claim token (completed/superseded
--     workers get stale_claim);
--   * the claim's lease is still UNEXPIRED (an expired worker cannot complete
--     even if no replacement has arrived: lease_expired).
-- Graph-identity mismatch clears the claim as before and refuses the outcome.
--
-- On success the claim is cleared and:
--   * due_at = v_now + COALESCE(p_retry_seconds, p_window_seconds);
--   * last_outcome = p_outcome, last_outcome_at = v_now;
--   * last_applied = p_applied (scheduling outcome recorded separately from
--     applied graph changes; observation always passes false);
--   * attempts resets to 0 only for a scheduling pass that completed
--     (`completed_empty`, `completed_observed`, `capped`), so failures and
--     unavailability keep counting toward caller-side backoff;
--   * last_completed_at advances only for completed_empty/completed_observed.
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
    p_now timestamptz DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_schedule%ROWTYPE;
    v_now timestamptz;
    v_retry_seconds INTEGER;
    v_next_due timestamptz;
    v_listed_namespace TEXT;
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

    -- Lock order: nondeleted organization -> active nondeleted DEFAULT graph
    -- -> schedule row. FOR SHARE serializes with promotion's FOR UPDATE on
    -- organizations (then graphs) without any graph->org inversion.
    PERFORM 1
       FROM public.organizations o
      WHERE o.id = p_org_id
        AND o.deleted_at IS NULL
        FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'graph_unlisted');
    END IF;

    SELECT g.namespace
      INTO v_listed_namespace
      FROM public.graphs g
     WHERE g.id = p_graph_id
       AND g.org_id = p_org_id
       AND g.kind = 'default'
       AND g.status = 'active'
       AND g.deleted_at IS NULL
       FOR SHARE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'graph_unlisted');
    END IF;

    SELECT * INTO v_row
      FROM public.memory_consolidation_schedule
     WHERE org_id = p_org_id AND graph_id = p_graph_id
       FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('completed', false, 'reason', 'not_claimed');
    END IF;

    -- Sample after all locks: a completion that waited past the lease expiry
    -- is lease_expired and never records its outcome.
    v_now := COALESCE(p_now, clock_timestamp());

    IF v_row.claim_token IS NULL OR v_row.claim_token IS DISTINCT FROM p_claim_token THEN
        RETURN jsonb_build_object(
            'completed', false,
            'reason', 'stale_claim',
            'outcome_ignored', true
        );
    END IF;

    IF v_row.graph_namespace IS DISTINCT FROM p_graph_namespace
       OR v_listed_namespace IS DISTINCT FROM p_graph_namespace THEN
        UPDATE public.memory_consolidation_schedule
           SET claim_token = NULL,
               claimed_by = NULL,
               lease_expires_at = NULL,
               updated_at = v_now
         WHERE org_id = p_org_id AND graph_id = p_graph_id;
        RETURN jsonb_build_object('completed', false, 'reason', 'identity_mismatch');
    END IF;

    IF v_row.lease_expires_at IS NULL
       OR v_row.lease_expires_at <= v_now THEN
        -- An expired claim is never completable, even before a replacement
        -- worker arrives; the row is left for lease-expiry takeover/renewal.
        RETURN jsonb_build_object(
            'completed', false,
            'reason', 'lease_expired',
            'outcome_ignored', true
        );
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
    TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, timestamptz, BOOLEAN
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, timestamptz, BOOLEAN
) TO service_role;

REVOKE ALL ON FUNCTION public.complete_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.complete_memory_consolidation_window(
    TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, INTEGER, INTEGER, BOOLEAN, timestamptz
) TO service_role;
