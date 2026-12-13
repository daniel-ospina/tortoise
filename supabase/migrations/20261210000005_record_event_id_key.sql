-- ============================================================================
-- Migration 20261210000005: `Event` keys on `id`, not on `event_id` (#15734)
-- ----------------------------------------------------------------------------
-- WHY. `:Event` identity is unified onto `id` across the graph, the journal
-- replay and this record (parent #15702, slice 1). Every other canonical label
-- already keys on `id` — Point, Subject, Object (#9881), Session — and `Event`
-- was the last holdout: its graph writers MERGEd on `eventId`, its record row
-- pinned `node_key = event_id`, and `_CANONICAL_ENTITY_ID_PROPS` named
-- `eventId` as the family's primary identity. Meanwhile the BELIEF fold
-- (`projection._fold_confidence_changed`) has always addressed an Event as
-- `MATCH (n:Event {id:$rid})`, so the one read path that decides belief
-- propagation used a key the writers were not required to set.
--
-- WHAT WAS ACTUALLY BROKEN. Two writers produced nodes the `id` identity did
-- not describe, and both are fixed at their writers in the same slice:
--   * `session_indexer` created `(:Event {eventId: …})` with NO `id` at all;
--   * `projection/entities.py::_event_guarded_merge`'s SUFFIX branch wrote
--     `id = <candidate>` beside `eventId = <suffixed>`, so two DISTINCT Events
--     shared one `id`.
-- This record inherited both shapes, because `EventRecorded` carries the
-- payload's `id` into the `id` COLUMN while it keys `node_key` on `eventId`.
--
-- ⛔ THE KEY VALUES DO NOT MOVE, AND THAT IS THE WHOLE POINT. `node_key` was
-- `event_id`; it becomes `id`, and `id` is back-filled to `event_id`. So every
-- surviving row keeps the key it already had, and there is deliberately NO
-- `public.relation` endpoint cascade and NO `node_identity` churn — unlike
-- #9881, which moved Object/Subject from `name` to `id`. The pre-flight below
-- ASSERTS that premise rather than assuming it: a row whose `node_key` is not
-- its `event_id` would mean this reasoning is wrong, and the migration stops
-- instead of re-keying something it does not understand.
--
-- SCOPE — the owner ruling of 2026-10-10, applied here exactly as
-- `20261012000001_record_event_stream.sql` and `20261027000001` apply it:
-- *there are no existing customers (only the dogfood instance)*, so this
-- migration contains NO migration-safety apparatus — no dual-write window, no
-- dual-read, no blue/green cutover, no rollback seam. It is a plain hard swap.
--
-- WHAT THE RE-KEY IS, AND IS NOT. The record is `replay(journal)`
-- (STORAGE-ARCHITECTURE §3), so rows written before this migration are DERIVED
-- data under an obsolete key shape: the backfill rewrites them into the shape a
-- replay under the new contract would have produced. It invents no information
-- — `id = event_id` is a value the row already holds on the other column.
--
-- A FORWARD migration, never an edit of 20261012000001: migrations are
-- append-only history, and the `check-migration-append-only` gate refuses an
-- edit to a landed file. The `key_property` CASE below is therefore re-declared
-- IN FULL, because `record_projection.key_properties()` (which
-- `cache_projection.KEY_PROPERTY` delegates to) takes the LAST declaration.
-- ============================================================================

-- ── 0. Backfill BOTH directions, before anything is asserted ────────────────
-- `event_id` WINS where the two disagree: it is the key the row was written
-- under and the identifier the writer actually intended; the disagreeing `id`
-- is either absent or the candidate the suffix branch failed to advance.
UPDATE public.event
   SET id = event_id
 WHERE event_id IS NOT NULL AND event_id <> ''
   AND (id IS NULL OR id <> event_id);

-- The reverse: an `id`-only row (a writer that set the canonical key directly)
-- gets the read alias, so the column every `.eventId` consumer reads stays
-- populated. Idempotent.
UPDATE public.event
   SET event_id = id
 WHERE id IS NOT NULL AND id <> ''
   AND (event_id IS NULL OR event_id = '');

-- ── 1. Pre-flight: name the conditions this contract cannot satisfy ─────────
-- Each of these would otherwise fail later inside `ADD CONSTRAINT` with a
-- Postgres message that says nothing about the cause.
DO $$
DECLARE
    idless      bigint;
    key_moved   bigint;
    dup_ids     bigint;
BEGIN
    SELECT count(*) INTO idless
      FROM public.event
     WHERE id IS NULL OR id = '' OR event_id IS NULL OR event_id = '';
    IF idless > 0 THEN
        RAISE EXCEPTION
            'record_event_id_key: % public.event row(s) carry no usable `id` '
            'or `event_id`. The (Event -> id) contract cannot be satisfied '
            'for them, and this migration will not mint an identity in SQL '
            '(#15734; the shape decision belongs to the writers). Replay them '
            'from a journal that carries the key, or delete those derived '
            'rows, then re-apply.', idless
            USING ERRCODE = 'raise_exception';
    END IF;

    -- The premise stated in this file's header: the key VALUES are unchanged.
    -- A row whose node_key is not its event_id means a key MOVE is required
    -- (and a relation/node_identity cascade this migration deliberately does
    -- not contain) — stop and find out why rather than re-keying blind.
    SELECT count(*) INTO key_moved
      FROM public.event
     WHERE node_key <> event_id;
    IF key_moved > 0 THEN
        RAISE EXCEPTION
            'record_event_id_key: % public.event row(s) have node_key <> '
            'event_id, so this re-key is a real KEY MOVE rather than the '
            'shape swap the header reasons about. Add the '
            'node_identity/relation cascade (see 20261027000001 for the '
            'pattern) before applying, or explain the rows.', key_moved
            USING ERRCODE = 'raise_exception';
    END IF;

    -- The split-brain this slice removes: two rows sharing one `id`. The
    -- (org_id, graph_id, event_id) primary key made it representable, and the
    -- suffix bug minted it. After step 0 it cannot survive, so a non-zero
    -- count here means step 0 could not repair it (a collision the backfill
    -- would have to choose between) — refuse rather than pick a winner.
    SELECT count(*) INTO dup_ids
      FROM (SELECT org_id, graph_id, id
              FROM public.event
             GROUP BY org_id, graph_id, id
            HAVING count(*) > 1) AS d;
    IF dup_ids > 0 THEN
        RAISE EXCEPTION
            'record_event_id_key: % (org_id, graph_id, id) group(s) hold more '
            'than one public.event row. `id` is becoming the identity, so this '
            'is the duplicate-identity shape #15734 exists to remove and this '
            'migration will not pick a survivor. Identify the rows and correct '
            'their `event_id`s, then re-apply.', dup_ids
            USING ERRCODE = 'raise_exception';
    END IF;
END $$;

-- ── 2. DROP the old key pin BEFORE the key is re-declared ──────────────────
-- ⛔ ORDER IS LOAD-BEARING (the bug #9881's own migration records): the old pin
-- is `CHECK (event_id IS NOT NULL AND node_key = event_id)`, and although step
-- 0 keeps that true, step 4 re-declares it against `id`. Dropping it here means
-- the table is unpinned only WITHIN this file, and re-applying is idempotent
-- (`DROP … IF EXISTS` + `ADD` in one statement, as 20261014000001 established).
ALTER TABLE public.event
    DROP CONSTRAINT IF EXISTS chk_event_node_key_is_contract_key;

-- ── 3. The contract itself: node_identity's generated CASE ─────────────────
-- `key_property` is GENERATED ALWAYS, so it cannot be altered in place — the
-- column is dropped and re-declared. Readers that parse this DDL take the LAST
-- declaration (`record_projection.key_properties`, which `cache_projection`
-- delegates to), which is why the re-declaration is a full CASE and not a diff.
ALTER TABLE public.node_identity
    DROP COLUMN IF EXISTS key_property,
    ADD COLUMN key_property text NOT NULL GENERATED ALWAYS AS (
        CASE node_label
            WHEN 'Point'   THEN 'id'
            WHEN 'Event'   THEN 'id'
            WHEN 'Subject' THEN 'id'
            WHEN 'Object'  THEN 'id'
            WHEN 'Source'  THEN 'url'
            WHEN 'Session' THEN 'id'
            -- Re-applied on every migrated container, so this CASE must key
            -- every label the live table ADMITS: `Concept` is added by
            -- `20261212000010_record_skos_concept_foundation.sql` (#15781) and
            -- its rows (#15783 seeds them) make this ADD raise
            -- `NotNullViolation` when the label is unnamed. `id`, as the
            -- foundation declares.
            WHEN 'Concept' THEN 'id'
        END) STORED;

COMMENT ON TABLE public.node_identity IS
    'Interface E: the canonical node key per label (Point=id, Event=id since #15734, Subject/Object=id since #9881, Source=url, Session=id). A foreign key in this schema is (node_label, node_key), never a bare id (#7955). The key is IMMUTABLE for every label; a name is a mutable natural key resolved to its id (#3590), never an identity. `Event.eventId` is a mirrored READ ALIAS carried beside the key, never the key itself. The ~9,700 legacy ids are OPAQUE AND VALID and are NOT normalised here (W1b, P2/P1-severe per #7955 §1.4).';

-- ── 4. The per-table pin, re-declared against the new key ──────────────────
-- BOTH NOT-NULL halves stay, and each closes a different fail-open shape:
--   * `id IS NOT NULL` — a bare `node_key = id` is NULL (not FALSE) when `id`
--     is NULL and would be silently satisfied (the shape #8179 P1 closed);
--   * `event_id IS NOT NULL` — it stays the mirrored read alias every
--     `.eventId` consumer and every response contract still reads, so a row
--     without it is a row a reader cannot find its identity on.
ALTER TABLE public.event
    DROP CONSTRAINT IF EXISTS chk_event_node_key_is_contract_key,
    ADD CONSTRAINT chk_event_node_key_is_contract_key CHECK (
        id IS NOT NULL AND event_id IS NOT NULL AND node_key = id
    );
