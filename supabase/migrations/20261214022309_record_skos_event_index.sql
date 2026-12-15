-- #16191. Transactional build: only this table's writers wait, and
-- cancellation cannot leave an invalid index behind on retry.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '60s';

CREATE INDEX IF NOT EXISTS idx_event_kind_concept
    ON public.event (org_id, graph_id, kind_concept_id)
    WHERE kind_concept_id IS NOT NULL;
