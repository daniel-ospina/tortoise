-- ============================================================================
-- Migration 20261231180000: Independent missed-observation deadline for the
-- memory-consolidation schedule (#17957, #17644, #16956)
-- ----------------------------------------------------------------------------
-- #17644/#17645 used schedule.due_at as the overdue threshold base. That
-- column is the RETRY clock: unavailable/failed/capped completions advance it
-- (retry backoff, or +window for capped), so repeated failures moved the alert
-- threshold forward indefinitely and a graph failing every day could never
-- become overdue. This forward-only migration adds a separate daily
-- observation deadline:
--
--   observation_due_at = the next daily observation deadline.
--     * first sight (claim insert): now;
--     * successful completion (completed_empty/completed_observed): now + window;
--     * every other outcome (failed, unavailable, capped, identity_changed,
--       skipped): UNCHANGED (the missed deadline stays missed until a
--       successful observation or a new eligibility period).
--
-- The overdue threshold is observation_due_at + window (one full daily window
-- past the missed deadline), evaluated independently of retry backoff. Existing
-- rows are backfilled from last_completed_at + window (the next daily deadline
-- after the last success), else the durable eligibility anchor, else due_at.
-- Eligibility transitions already DELETE the schedule row (20261229030000), so
-- promotion/deletion starts a fresh deadline. Rows inserted directly without
-- the column fall back to last_completed_at + window, then due_at.
--
-- The overdue flag RPC now treats only completed_empty/completed_observed in
-- the trailing window as coverage (a failed/unavailable/capped attempt is not
-- an observation), compares the missed deadline, and reports the actual next
-- retry (GREATEST(due_at, now)).
--
-- Historical migrations are untouched. Lock order, fencing, leases, grants,
-- RLS and service-role-only access are unchanged.
-- ============================================================================

ALTER TABLE public.memory_consolidation_schedule
    ADD COLUMN IF NOT EXISTS observation_due_at timestamptz;

COMMENT ON COLUMN public.memory_consolidation_schedule.observation_due_at IS
    '#17957: next daily observation deadline; overdue alert fires one full window past it; independent of retry due_at';

UPDATE public.memory_consolidation_schedule s
   SET observation_due_at = COALESCE(
       CASE WHEN s.last_completed_at IS NOT NULL
            THEN s.last_completed_at + make_interval(secs => s.window_seconds)
            ELSE NULL END,
       (SELECT e.first_seen_at
          FROM public.memory_consolidation_eligibility e
         WHERE e.org_id = s.org_id
           AND e.graph_id = s.graph_id
           AND e.graph_namespace = s.graph_namespace),
       s.due_at
   )
 WHERE s.observation_due_at IS NULL;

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
        (org_id, graph_id, graph_namespace, due_at, observation_due_at,
         window_seconds, updated_at)
    VALUES
        (p_org_id, p_graph_id, p_graph_namespace,
         COALESCE(p_now, clock_timestamp()),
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
           observation_due_at = CASE
               WHEN v_inserted = 1 THEN v_now
               ELSE COALESCE(observation_due_at, due_at)
           END,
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
           observation_due_at = CASE
               WHEN p_outcome IN ('completed_empty', 'completed_observed')
                   THEN v_now + make_interval(secs => p_window_seconds)
               ELSE COALESCE(observation_due_at, due_at)
           END,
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

CREATE OR REPLACE FUNCTION public.flag_memory_consolidation_overdue(
    p_org_id TEXT,
    p_graph_id TEXT,
    p_graph_namespace TEXT,
    p_owner TEXT,
    p_window_seconds INTEGER DEFAULT 86400,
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
    v_window_start timestamptz;
    v_deadline timestamptz;
    v_listed_namespace TEXT;
BEGIN
    IF p_org_id IS NULL OR btrim(p_org_id) = '' THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'missing_org_id');
    END IF;
    IF p_graph_id IS NULL OR btrim(p_graph_id) = '' THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'missing_graph_id');
    END IF;
    IF p_graph_namespace IS NULL OR btrim(p_graph_namespace) = '' THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'missing_graph_namespace');
    END IF;
    IF p_owner IS NULL OR btrim(p_owner) = '' THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'missing_owner');
    END IF;
    IF p_window_seconds IS NULL OR p_window_seconds < 60 OR p_window_seconds > 2678400 THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'invalid_window_seconds');
    END IF;

    -- Lock order: nondeleted organization FOR SHARE -> active nondeleted
    -- DEFAULT graph FOR SHARE -> schedule row FOR UPDATE. Matches
    -- promote_default_graph and the schedule RPCs; a deleted org/graph is
    -- never overdue-eligible. p_now DEFAULT NULL samples clock_timestamp()
    -- AFTER the schedule row lock, so a flag that waited on a lock revalidates
    -- due+window and lease state at the fresh post-wait instant.
    PERFORM 1
       FROM public.organizations o
      WHERE o.id = p_org_id
        AND o.deleted_at IS NULL
        FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'not_eligible');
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
        RETURN jsonb_build_object('flagged', false, 'reason', 'not_eligible');
    END IF;
    IF v_listed_namespace IS DISTINCT FROM p_graph_namespace THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'identity_mismatch',
            'listed_graph_namespace', v_listed_namespace
        );
    END IF;

    SELECT * INTO v_row
      FROM public.memory_consolidation_schedule
     WHERE org_id = p_org_id AND graph_id = p_graph_id
       FOR UPDATE;

    IF NOT FOUND THEN
        -- Never scheduled: there is no row to durably flag; the report still
        -- names it as unknown coverage / overdue with the owner and next retry.
        RETURN jsonb_build_object('flagged', false, 'reason', 'not_scheduled');
    END IF;
    -- Sample after the row lock: a flag call that waited past the overdue
    -- threshold (or lease boundary) decides from the post-wait instant.
    v_now := COALESCE(p_now, clock_timestamp());
    IF v_row.graph_namespace <> p_graph_namespace THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'identity_mismatch');
    END IF;
    IF v_row.lease_expires_at IS NOT NULL AND v_row.lease_expires_at > v_now THEN
        RETURN jsonb_build_object('flagged', false, 'reason', 'lease_held');
    END IF;

    v_window_start := v_now - make_interval(secs => p_window_seconds);
    -- #17957: only a successful observation inside the trailing window is
    -- coverage. A failed/unavailable/capped attempt is NOT coverage and must
    -- never suppress the missed-observation alert while retries continue.
    IF v_row.last_outcome IN ('completed_empty', 'completed_observed')
       AND v_row.last_outcome_at IS NOT NULL
       AND v_row.last_outcome_at > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'observed_in_window',
            'last_outcome', v_row.last_outcome
        );
    END IF;
    -- #17957: the alert threshold is the independent missed daily observation
    -- deadline, not the retry clock (due_at advances on failures/backoff).
    -- Legacy/direct-inserted rows without the column follow the same fallback
    -- order as the Python report: last successful observation + window, then
    -- the durable eligibility anchor, then due_at.
    IF v_row.observation_due_at IS NOT NULL THEN
        v_deadline := v_row.observation_due_at;
    ELSIF v_row.last_completed_at IS NOT NULL THEN
        v_deadline := v_row.last_completed_at
                     + make_interval(secs => p_window_seconds);
    ELSE
        SELECT e.first_seen_at INTO v_deadline
          FROM public.memory_consolidation_eligibility e
         WHERE e.org_id = p_org_id
           AND e.graph_id = p_graph_id
           AND e.graph_namespace = p_graph_namespace;
        v_deadline := COALESCE(v_deadline, v_row.due_at);
    END IF;
    -- One full daily window past the missed deadline; equality is overdue.
    IF v_deadline > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'not_yet_overdue',
            'due_at', v_row.due_at,
            'observation_due_at', v_deadline,
            'overdue_after', v_deadline + make_interval(secs => p_window_seconds)
        );
    END IF;
    -- The operator alert names the ACTUAL next retry, even when retries keep
    -- moving it into the future; a past due instant means retry is due now.
    IF v_row.overdue_flagged_at IS NOT NULL AND v_row.overdue_flagged_at > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'already_flagged',
            'overdue', true,
            'overdue_count', v_row.overdue_count,
            'owner', v_row.overdue_owner,
            'observation_due_at', v_deadline,
            'overdue_after', v_deadline + make_interval(secs => p_window_seconds),
            'next_retry_at', GREATEST(v_row.due_at, v_now)
        );
    END IF;

    UPDATE public.memory_consolidation_schedule
       SET overdue_flagged_at = v_now,
           overdue_owner = p_owner,
           overdue_count = overdue_count + 1,
           updated_at = v_now
     WHERE org_id = p_org_id AND graph_id = p_graph_id
     RETURNING * INTO v_row;

    RETURN jsonb_build_object(
        'flagged', true,
        'overdue', true,
        'overdue_count', v_row.overdue_count,
        'owner', v_row.overdue_owner,
        'observation_due_at', v_deadline,
        'overdue_after', v_deadline + make_interval(secs => p_window_seconds),
        'next_retry_at', GREATEST(v_row.due_at, v_now)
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

REVOKE ALL ON FUNCTION public.flag_memory_consolidation_overdue(
    TEXT, TEXT, TEXT, TEXT, INTEGER, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.flag_memory_consolidation_overdue(
    TEXT, TEXT, TEXT, TEXT, INTEGER, timestamptz
) TO service_role;
