-- ============================================================================
-- Migration 20261229030000: Durable eligibility anchor and eligibility-period
-- transitions for memory-consolidation graphs (#17644, #17645)
-- ----------------------------------------------------------------------------
-- #17644 requires the accountable overdue action to fire only after ONE FULL
-- DAILY WINDOW PAST DUE, and to work for an eligible graph that has NEVER been
-- scheduled (no schedule row yet). Without a durable eligibility clock, a
-- missing graph has no due_at to measure against, and public.graphs.created_at
-- is NOT a safe substitute: a graph can be created long ago, become default,
-- be demoted, and be RE-PROMOTED later reusing the SAME graph id and
-- namespace (supabase/migrations/20261102000001_graphs_promote_default.sql
-- moves kind='default' between rows). A stale anchor or schedule row from an
-- earlier eligibility period would make the re-promoted graph look instantly
-- overdue and carry an old lease/completed status.
--
-- 1. public.memory_consolidation_eligibility (org_id, graph_id) ->
--    first_seen_at: the instant the independent roster first observed this
--    eligibility period. anchor_memory_consolidation_eligibility validates
--    that the organization is active and nondeleted and (org, graph,
--    namespace) is an ACTUAL active nondeleted DEFAULT graph before inserting.
--    It locks in the SAME order as promote_default_graph: nondeleted
--    organization FOR SHARE -> active DEFAULT graph FOR SHARE -> insert (no
--    graph->organization FK deadlock). It refuses wrong org / deleted org /
--    wrong namespace / deleted / demoted graphs WITHOUT creating or
--    overwriting a row, and is idempotent on repeats (preserves first seen).
--    p_now DEFAULT NULL: production samples clock_timestamp() AFTER all locks
--    and the first-insert wait; non-NULL p_now is a deterministic test-only
--    override.
--
-- 2. Triggers on public.graphs and public.organizations: any transition of
--    the active-default graph predicate (kind='default' AND status='active'
--    AND deleted_at IS NULL) — or a namespace change while active-default —
--    or an organization's deleted_at active-state transition ENDS the old
--    eligibility period and DISCARDS its durable state (schedule row: lease,
--    completion status, due_at, attempts, overdue flags; eligibility anchor).
--    The triggers fire inside the promotion / soft-delete / restore
--    transaction on every transition, so an A -> B -> A promotion or a
--    delete -> restore entirely between two sweep polls still starts a brand
--    new eligibility period with a fresh anchor and a fresh due deadline.
--    Historical migrations are untouched.
--
-- 3. Treatment of transient control-plane failures stays in the Python
--    report/sweep: an unreadable eligibility/roster/schedule walk is reported
--    as unknown coverage and never triggers a false overdue or a destructive
--    reset — only an actual graph transition fires the trigger.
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
    p_now timestamptz DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_eligibility%ROWTYPE;
    v_now timestamptz;
    v_inserted INTEGER := 0;
    v_listed_namespace TEXT;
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

    -- Lock order: nondeleted organization FOR SHARE -> active DEFAULT graph
    -- FOR SHARE -> eligibility row / insert. Matches promote_default_graph
    -- and prevents the graph->organization FK-key-share deadlock (40P01).
    PERFORM 1
       FROM public.organizations o
      WHERE o.id = p_org_id
        AND o.deleted_at IS NULL
        FOR SHARE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('anchored', false, 'reason', 'not_eligible');
    END IF;

    -- Validate the ACTUAL active nondeleted default (org, graph, namespace)
    -- before inserting anything. FOR SHARE serializes against promotion /
    -- status / deleted_at updates, whose triggers delete eligibility state on
    -- transitions.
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
        -- Wrong org, missing graph, deleted, or demoted (not active default):
        -- never insert an unrelated/incorrect anchor.
        RETURN jsonb_build_object('anchored', false, 'reason', 'not_eligible');
    END IF;
    IF v_listed_namespace IS DISTINCT FROM p_graph_namespace THEN
        -- Active default exists for this graph, but the stated namespace is
        -- wrong: refuse WITHOUT inserting or overwriting.
        RETURN jsonb_build_object(
            'anchored', false,
            'reason', 'identity_mismatch',
            'listed_graph_namespace', v_listed_namespace
        );
    END IF;

    -- First insert may WAIT on a concurrent first-insert transaction. Placeholder
    -- first_seen_at is replaced by the fresh post-insert clock below when THIS
    -- insert created the row; a loser returns the winner's stored anchor.
    INSERT INTO public.memory_consolidation_eligibility
        (org_id, graph_id, graph_namespace, first_seen_at, updated_at)
    VALUES (p_org_id, p_graph_id, p_graph_namespace,
            COALESCE(p_now, clock_timestamp()),
            COALESCE(p_now, clock_timestamp()))
    ON CONFLICT (org_id, graph_id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    IF v_inserted = 1 THEN
        v_now := COALESCE(p_now, clock_timestamp());
        UPDATE public.memory_consolidation_eligibility
           SET first_seen_at = v_now,
               updated_at = v_now
         WHERE org_id = p_org_id AND graph_id = p_graph_id
         RETURNING * INTO v_row;
    ELSE
        SELECT * INTO v_row
          FROM public.memory_consolidation_eligibility
         WHERE org_id = p_org_id AND graph_id = p_graph_id;
    END IF;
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

-- ----------------------------------------------------------------------------
-- Eligibility-period transition trigger on public.graphs
-- ----------------------------------------------------------------------------
-- Fires inside the transaction that promotes/demotes/deletes/restores a
-- default graph. Ending the old period DISCARDS its durable schedule state and
-- eligibility anchor so the next period gets a fresh deadline and can never
-- inherit an old lease or completed status (A -> B -> A between two polls
-- still triggers on both transitions).
CREATE OR REPLACE FUNCTION public.memory_consolidation_graph_eligibility_transition()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_old_eligible BOOLEAN;
    v_new_eligible BOOLEAN;
BEGIN
    v_old_eligible := (OLD.kind = 'default' AND OLD.status = 'active'
                       AND OLD.deleted_at IS NULL);
    v_new_eligible := (NEW.kind = 'default' AND NEW.status = 'active'
                       AND NEW.deleted_at IS NULL);
    IF v_old_eligible IS DISTINCT FROM v_new_eligible
       OR (v_new_eligible
           AND OLD.namespace IS DISTINCT FROM NEW.namespace) THEN
        DELETE FROM public.memory_consolidation_schedule
         WHERE org_id = NEW.org_id AND graph_id = NEW.id;
        DELETE FROM public.memory_consolidation_eligibility
         WHERE org_id = NEW.org_id AND graph_id = NEW.id;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_memory_consolidation_graph_eligibility_transition
    ON public.graphs;
CREATE TRIGGER trg_memory_consolidation_graph_eligibility_transition
    AFTER UPDATE OF kind, status, deleted_at, namespace ON public.graphs
    FOR EACH ROW
    EXECUTE FUNCTION public.memory_consolidation_graph_eligibility_transition();

-- Organization soft-delete/restore also ends/re-starts eligibility state for
-- that org's graphs, so a later restore cannot inherit an old lease/deadline.
CREATE OR REPLACE FUNCTION public.memory_consolidation_org_eligibility_transition()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
BEGIN
    IF (OLD.deleted_at IS NULL) IS DISTINCT FROM (NEW.deleted_at IS NULL) THEN
        DELETE FROM public.memory_consolidation_schedule
         WHERE org_id = NEW.id;
        DELETE FROM public.memory_consolidation_eligibility
         WHERE org_id = NEW.id;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_memory_consolidation_org_eligibility_transition
    ON public.organizations;
CREATE TRIGGER trg_memory_consolidation_org_eligibility_transition
    AFTER UPDATE OF deleted_at ON public.organizations
    FOR EACH ROW
    EXECUTE FUNCTION public.memory_consolidation_org_eligibility_transition();

REVOKE ALL ON FUNCTION public.anchor_memory_consolidation_eligibility(
    TEXT, TEXT, TEXT, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.anchor_memory_consolidation_eligibility(
    TEXT, TEXT, TEXT, timestamptz
) TO service_role;

REVOKE ALL ON FUNCTION public.memory_consolidation_graph_eligibility_transition()
    FROM public, anon, authenticated;

REVOKE ALL ON FUNCTION public.memory_consolidation_org_eligibility_transition()
    FROM public, anon, authenticated;
