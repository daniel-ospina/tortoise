-- ============================================================================
-- Migration 20261229010000: Accountable overdue flag for the memory-consolidation
-- schedule (#17644, #16956)
-- ----------------------------------------------------------------------------
-- The coverage report for one daily observation window distinguishes completed
-- empty / observed / capped / failed / unknown coverage. When an eligible
-- graph's window has NO observation outcome at all (unknown coverage), the
-- overdue action names an accountable owner and the next retry, and this RPC
-- makes that action durable on the schedule row (overdue_flagged_at +
-- overdue_owner + overdue_count, added in 20261229000000).
--
-- Throttled per window: an already-flagged row returns `already_flagged`
-- instead of incrementing again, so a periodic sweep does not re-count the
-- same overdue window. No customer message is sent by this RPC or its caller.
-- ============================================================================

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
    IF v_row.last_outcome_at IS NOT NULL AND v_row.last_outcome_at > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'observed_in_window',
            'last_outcome', v_row.last_outcome
        );
    END IF;
    -- #17644 "after one daily window": durable due + window requirement. A
    -- graph that has only just reached due (or is still within window of its
    -- due instant) is NOT overdue yet; alert only once a full window elapsed
    -- past due_at. Equality is overdue (due_at == window_start -> due_at + window == now).
    IF v_row.due_at > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'not_yet_overdue',
            'due_at', v_row.due_at,
            'overdue_after', v_row.due_at + make_interval(secs => p_window_seconds)
        );
    END IF;
    IF v_row.overdue_flagged_at IS NOT NULL AND v_row.overdue_flagged_at > v_window_start THEN
        RETURN jsonb_build_object(
            'flagged', false,
            'reason', 'already_flagged',
            'overdue', true,
            'overdue_count', v_row.overdue_count,
            'owner', v_row.overdue_owner,
            'next_retry_at', v_row.due_at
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
        'next_retry_at', v_row.due_at
    );
END;
$$;

REVOKE ALL ON FUNCTION public.flag_memory_consolidation_overdue(
    TEXT, TEXT, TEXT, TEXT, INTEGER, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.flag_memory_consolidation_overdue(
    TEXT, TEXT, TEXT, TEXT, INTEGER, timestamptz
) TO service_role;
