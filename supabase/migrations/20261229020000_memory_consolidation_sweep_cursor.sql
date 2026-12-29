-- ============================================================================
-- Migration 20261229020000: Durable fair-progress cursor for the memory-
-- consolidation sweep (#17643, #17645)
-- ----------------------------------------------------------------------------
-- The hosted sweep must inspect a bounded number of eligible graphs per poll
-- (so idle cost stays bounded) while still reaching EVERY eligible graph over
-- time, even when the roster is larger than the per-poll bound and even when
-- leading rows are not due, leased or failed. A per-process cursor would reset
-- on the 1-3 h deploy cadence (#16956 repro 8077339370) and starve the tail
-- again, so the rotation position is durable control-plane state:
--
--   public.memory_consolidation_sweep_cursor — one singleton row ('global')
--   holding the last INSPECTED (org_id, graph_id) key in the deterministic
--   (org_id, graph_id) roster order. The next sweep starts strictly after
--   that key and wraps around; each pass advances the cursor to the last key
--   it inspected. Every eligible graph is therefore inspected within
--   ceil(N / inspection_budget) polls regardless of its neighbours' due/lease/
--   failure state.
--
-- `advance_memory_consolidation_sweep_cursor` is a compare-and-set on the
-- cursor read at pass start (p_now DEFAULT NULL samples clock_timestamp()
-- after its row lock/insert wait; non-NULL p_now is test-only): a slower concurrent worker cannot roll the
-- cursor backwards (it gets `cursor_moved` with the current value, and its
-- already-claimed work is still valid because claims are fenced on the
-- schedule row). The cursor is advisory ordering state only — it never gates
-- a claim, never replaces the per-graph expiring lease, and is not a scheduling
-- outcome.
--
-- Service-role only, like the schedule table (20261229000000).
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.memory_consolidation_sweep_cursor (
    id              TEXT PRIMARY KEY CHECK (id = 'global'),
    after_org_id    TEXT,
    after_graph_id  TEXT,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CHECK ((after_org_id IS NULL) = (after_graph_id IS NULL))
);

ALTER TABLE public.memory_consolidation_sweep_cursor ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS memory_consolidation_sweep_cursor_service_role_all
    ON public.memory_consolidation_sweep_cursor;
CREATE POLICY memory_consolidation_sweep_cursor_service_role_all
    ON public.memory_consolidation_sweep_cursor
    FOR ALL TO service_role USING (true) WITH CHECK (true);

REVOKE ALL ON TABLE public.memory_consolidation_sweep_cursor
    FROM public, anon, authenticated;
GRANT ALL ON TABLE public.memory_consolidation_sweep_cursor TO service_role;

CREATE OR REPLACE FUNCTION public.advance_memory_consolidation_sweep_cursor(
    p_after_org_id TEXT,
    p_after_graph_id TEXT,
    p_expected_org_id TEXT DEFAULT NULL,
    p_expected_graph_id TEXT DEFAULT NULL,
    p_now timestamptz DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_catalog
AS $$
DECLARE
    v_row public.memory_consolidation_sweep_cursor%ROWTYPE;
    v_now timestamptz;
    v_inserted INTEGER := 0;
BEGIN
    IF p_after_org_id IS NULL OR btrim(p_after_org_id) = ''
       OR p_after_graph_id IS NULL OR btrim(p_after_graph_id) = '' THEN
        RETURN jsonb_build_object('advanced', false, 'reason', 'missing_cursor_key');
    END IF;
    IF (p_expected_org_id IS NULL) <> (p_expected_graph_id IS NULL) THEN
        RETURN jsonb_build_object('advanced', false, 'reason', 'invalid_expected_cursor');
    END IF;

    SELECT * INTO v_row
      FROM public.memory_consolidation_sweep_cursor
     WHERE id = 'global'
       FOR UPDATE;

    IF FOUND THEN
        v_now := COALESCE(p_now, clock_timestamp());
        IF v_row.after_org_id IS DISTINCT FROM p_expected_org_id
           OR v_row.after_graph_id IS DISTINCT FROM p_expected_graph_id THEN
            RETURN jsonb_build_object(
                'advanced', false,
                'reason', 'cursor_moved',
                'after_org_id', v_row.after_org_id,
                'after_graph_id', v_row.after_graph_id
            );
        END IF;
        IF v_row.after_org_id IS NOT DISTINCT FROM p_after_org_id
           AND v_row.after_graph_id IS NOT DISTINCT FROM p_after_graph_id THEN
            RETURN jsonb_build_object(
                'advanced', false,
                'reason', 'unchanged',
                'after_org_id', v_row.after_org_id,
                'after_graph_id', v_row.after_graph_id
            );
        END IF;
        UPDATE public.memory_consolidation_sweep_cursor
           SET after_org_id = p_after_org_id,
               after_graph_id = p_after_graph_id,
               updated_at = v_now
         WHERE id = 'global';
        RETURN jsonb_build_object(
            'advanced', true,
            'after_org_id', p_after_org_id,
            'after_graph_id', p_after_graph_id
        );
    END IF;

    -- No row visible. A caller that expected an existing cursor cannot
    -- initialize one: the expected cursor is gone (cursor_moved, absent).
    IF p_expected_org_id IS NOT NULL OR p_expected_graph_id IS NOT NULL THEN
        RETURN jsonb_build_object(
            'advanced', false,
            'reason', 'cursor_moved',
            'after_org_id', NULL,
            'after_graph_id', NULL
        );
    END IF;

    -- Concurrent first advances race on the singleton primary key: one INSERT
    -- wins, the other ON CONFLICT DO NOTHING waits and then reads the row
    -- under lock (no 23505 unique_violation escapes to the caller).
    INSERT INTO public.memory_consolidation_sweep_cursor
        (id, after_org_id, after_graph_id, updated_at)
    VALUES ('global', p_after_org_id, p_after_graph_id,
            COALESCE(p_now, clock_timestamp()))
    ON CONFLICT (id) DO NOTHING;
    GET DIAGNOSTICS v_inserted = ROW_COUNT;

    IF v_inserted = 1 THEN
        v_now := COALESCE(p_now, clock_timestamp());
        UPDATE public.memory_consolidation_sweep_cursor
           SET updated_at = v_now
         WHERE id = 'global';
        RETURN jsonb_build_object(
            'advanced', true,
            'after_org_id', p_after_org_id,
            'after_graph_id', p_after_graph_id
        );
    END IF;

    SELECT * INTO v_row
      FROM public.memory_consolidation_sweep_cursor
     WHERE id = 'global'
       FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object(
            'advanced', false, 'reason', 'cursor_unavailable');
    END IF;

    -- A concurrent first advance won. Our expected cursor was NULL/NULL, and
    -- the row now exists, so the cursor moved relative to what we read.
    RETURN jsonb_build_object(
        'advanced', false,
        'reason', 'cursor_moved',
        'after_org_id', v_row.after_org_id,
        'after_graph_id', v_row.after_graph_id
    );
END;
$$;

REVOKE ALL ON FUNCTION public.advance_memory_consolidation_sweep_cursor(
    TEXT, TEXT, TEXT, TEXT, timestamptz
) FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.advance_memory_consolidation_sweep_cursor(
    TEXT, TEXT, TEXT, TEXT, timestamptz
) TO service_role;
