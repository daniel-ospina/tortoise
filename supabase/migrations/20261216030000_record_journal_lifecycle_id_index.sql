-- #16472. Partial target-id index on `public.journal_event` so the batch
-- lifecycle read's id-coordinate arm (`payload ->> 'id' = ANY($ids)`) is an
-- index seek instead of a tenant-wide sequential scan. The predicate is the
-- SAME unwrapped `payload -> 'event'` expression `_LIFECYCLE_EVENTS_FOR_BATCH_SQL`
-- narrows by, and the partial `WHERE` matches exactly the rows that arm can
-- return (`EntityMutated` state-status writes and the Object/Subject creation
-- records).
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '60s';

CREATE INDEX IF NOT EXISTS idx_journal_event_lifecycle_target_id
  ON public.journal_event (org_id, graph_id, (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) ->> 'id'))
  WHERE (event_type = 'EntityMutated' AND jsonb_typeof(payload -> 'state' -> 'status') = 'string') OR (event_type IN ('ObjectRegistered', 'SubjectAdded'));
