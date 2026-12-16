-- #16472. Partial `EventRecorded` indexes on `public.journal_event` so the batch
-- lifecycle read's `EventRecorded` arms (object-name and the two
-- `about_entities` spellings) are index seeks instead of a tenant-wide
-- sequential scan. Each partial `WHERE` matches exactly the rows its arm can
-- return (`IS NOT NULL` on the same unwrapped expression the arm predicates
-- on), so an unindexed arm stays a scan and an indexed arm stays cheap.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '60s';

CREATE INDEX IF NOT EXISTS idx_journal_event_recorded_object
  ON public.journal_event (org_id, graph_id, (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) ->> 'object'))
  WHERE event_type = 'EventRecorded' AND (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) ->> 'object') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_journal_event_recorded_about_entities
  ON public.journal_event USING gin ((COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) -> 'about_entities'))
  WHERE event_type = 'EventRecorded' AND (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) -> 'about_entities') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_journal_event_recorded_about_entities_camel
  ON public.journal_event USING gin ((COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) -> 'aboutEntities'))
  WHERE event_type = 'EventRecorded' AND (COALESCE(CASE WHEN jsonb_typeof(payload -> 'event') = 'object' THEN payload -> 'event' ELSE NULL END, payload) -> 'aboutEntities') IS NOT NULL;
