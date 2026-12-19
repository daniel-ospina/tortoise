-- Migration 20261219000000: Partial Session lifecycle indexes on public.journal_event (#16861)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- `_session_allow_new_sql` / `_session_replay_ok_sql` (#16573) probe
-- `public.journal_event` for SessionRecorded / SessionDeleted deliveries on
-- every Session write. Production holds ~1.86M journal rows (~5 GB) with no
-- index covering those event types, so `NOT EXISTS` scanned the tenant-wide
-- journal (via `idx_journal_event_node`) and hit the statement timeout
-- (QueryCanceled 57014), making `POST /v1/sessions` return 504.
--
-- `public.journal_event` has RLS enabled and `tortoise_record_app` is
-- NOBYPASSRLS, so PostgreSQL refuses to push a non-LEAKPROOF predicate ahead
-- of the RLS security barrier. The jsonb operators the Session probes use
-- (`=`, `->>`) are non-LEAKPROOF, which is why these indexes are built on
-- LEAKPROOF columns ONLY (org_id text, graph_id text, event_type text,
-- recorded_at timestamptz, seq bigint) with a LEAKPROOF partial predicate
-- (event_type IN (...)). The Session probes spell that literal IN list in
-- their WHERE clause so the planner can prove the partial index predicate,
-- and compare a known `recorded_at` directly so it can enter the Index Cond.
--
-- Two small indexes, both covering only Session lifecycle rows (~0.7% of the
-- journal):
--   * `idx_journal_event_session_lifecycle` serves the delivery-identity probe
--     (`event_type`, optional `recorded_at`, then `seq`).
--   * `idx_journal_event_session_lifecycle_seq` serves the positional probes
--     (`seq > position` / `seq < position`), whose ordering makes a plain
--     `seq` range an Index Cond instead of a scan over every Session row.
--
-- Re-apply safe (`CREATE INDEX IF NOT EXISTS` + ANALYZE).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '120s';

CREATE INDEX IF NOT EXISTS idx_journal_event_session_lifecycle
  ON public.journal_event (org_id, graph_id, event_type, recorded_at, seq)
  WHERE event_type IN ('SessionRecorded', 'SessionDeleted');

CREATE INDEX IF NOT EXISTS idx_journal_event_session_lifecycle_seq
  ON public.journal_event (org_id, graph_id, seq)
  WHERE event_type IN ('SessionRecorded', 'SessionDeleted');

ANALYZE public.journal_event;
