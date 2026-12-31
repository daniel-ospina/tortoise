-- ============================================================================
-- Migration 20261230183000: per-pointer retrieval score telemetry (#17224)
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Phase-3 calibration of automatic memory injection needs precision/noise
-- segmented by retrieval score band (`<0.42`, `0.42-0.52`, `0.52-0.58`,
-- `0.58-0.70`, `>=0.70`, `unembedded` — directly matching the dense relevance
-- and corroboration floors in `tortoise/volunteer.py`).
--
-- `public.memory_injection_events` previously stored only `surfaced_ids`, so
-- Phase-3 could not attribute noise or misses to specific score bands. This
-- migration adds a single nullable compact `surfaced_scores jsonb` column
-- holding only whitelisted numeric/closed-enum retrieval metrics keyed by
-- opaque typed entity ref (zero prose, ~40 B/pointer, NULL on empty/digest
-- events). Covered by the table's existing RLS policies, FK cascade on
-- `public.graphs(org_id, id)`, and 180-day TTL purge helper.
--
-- Re-apply safe (`ADD COLUMN IF NOT EXISTS` + guarded `pg_constraint` check).
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';

ALTER TABLE public.memory_injection_events
    ADD COLUMN IF NOT EXISTS surfaced_scores jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint
        WHERE conname = 'memory_injection_events_surfaced_scores_object_chk'
          AND conrelid = 'public.memory_injection_events'::regclass
    ) THEN
        ALTER TABLE public.memory_injection_events
            ADD CONSTRAINT memory_injection_events_surfaced_scores_object_chk
            CHECK (
                surfaced_scores IS NULL
                OR pg_catalog.jsonb_typeof(surfaced_scores) = 'object'
            );
    END IF;
END $$;

COMMENT ON COLUMN public.memory_injection_events.surfaced_scores IS
    'Compact per-pointer retrieval score metadata keyed by typed ref (#17224 Phase 3): whitelisted numeric/closed-enum fields (vec, score, ep, band, rank) only, never prose.';
