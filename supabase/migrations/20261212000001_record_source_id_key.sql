-- ============================================================================
-- Migration 20261212000001: `Source` keys on `id`, not on `url` (#15735)
-- ----------------------------------------------------------------------------
-- WHY. `:Source` identity is unified onto an immutable canonical `id` across the
-- graph, the journal replay and this record (parent #15702, slice 2). Every other
-- canonical label already keys on `id` — Point/Subject/Object (#9881), Event
-- (#15734), Session — and `Source` was the last holdout: its graph writers
-- MERGEd on `url`, this record pinned `node_key = url`, and a `url` is a MUTABLE
-- natural key. It is not even single-valued per identity since #5012 folded URL
-- variants onto one node (`canonicalUrl` + `urlAliases` hold the rest), so a row
-- keyed on it cannot express the model: a rename MOVES the key, dragging every
-- incident `relation` endpoint into a key migration that the composite FKs
-- (`ON DELETE CASCADE` only, non-deferrable CHECKs) make expensive and lossy.
--
-- WHAT MOVES, AND WHY THE KEY ALMOST DOES NOT. Both source doors have always
-- stamped `id` (`SourceCreated` with the source key, `DocumentCreated` with the
-- document id), so for every row either door wrote `id` is populated and, for a
-- SOURCE row, equal to its `url` — which was `node_key`. Those rows keep their
-- key: this file is a SHAPE SWAP for them, not a key move. Only a row that
-- carries NO `id` at all is backfilled, and it is backfilled with its own `url`
-- — the value the graph's heal stamps on an id-less node, and the identity a
-- pre-#15735 journal line already names. The `node_identity`/`relation` cascade
-- (`20261027000001`'s pattern) is still carried, because `relation.src_key`/
-- `tgt_key` and the table's own FK are a `(node_label, node_key)` JOIN and a
-- store that somehow disagrees must not be re-keyed without its endpoints — but
-- on the shape reasoned about here every cascade step is a 0-row no-op.
--
-- ⛔ THE CASCADE IS NOT OPTIONAL AND AN EARLIER CUT OF THIS FILE OMITTED IT. That
-- cut backfilled `id` and then re-pinned `CHECK (node_key = id)` against rows
-- whose `node_key` was still the url — so the ADD CONSTRAINT died on exactly the
-- population the file exists to repair, AFTER the old pin had already been
-- dropped. The pre-flight that was supposed to catch it read
-- `node_key <> id AND node_key <> url`, which is FALSE for a backfilled row and
-- so reported a clean store (review P0, #15735). The steps below are ordered so
-- that every assertion is made against the POST-move state.
--
-- SCOPE — the owner ruling of 2026-10-10, applied here exactly as
-- `20261012000001_record_event_stream.sql` and `20261210000005` apply it:
-- *there are no existing customers (only the dogfood instance)*, so this
-- migration contains NO migration-safety apparatus — no dual-write window, no
-- dual-read, no blue/green cutover, no rollback seam. It is a plain hard swap.
--
-- RE-APPLY SAFE BY CONSTRUCTION. Every step is scoped to rows that still
-- disagree (`WHERE id IS NULL`, `WHERE node_key <> id`), the
-- parent identities are inserted with `ON CONFLICT DO NOTHING`, and the two
-- constraints are `DROP … IF EXISTS` + `ADD` in ONE statement. A second apply
-- finds nothing to do, which the PGlite rollback drill measures rather than
-- assumes.
--
-- A FORWARD migration, never an edit of 20261012000001: migrations are
-- append-only history, and the `check-migration-append-only` gate refuses an
-- edit to a landed file. The `key_property` CASE below is therefore re-declared
-- IN FULL, because `record_projection.key_properties()` (which
-- `cache_projection.KEY_PROPERTY` delegates to) takes the LAST declaration.
-- ============================================================================

-- ── 1. Backfill `id` ONLY for the rows that carry none ─────────────────────
-- ⛔ THE POPULATION IS `id IS NULL`, AND NOTHING WIDER — an earlier cut of this
-- file used a prefix test instead of `id IS NULL` and thereby re-keyed
-- every DOCUMENT row
-- (`DocumentCreated` stamps `doc_<rel-path>` / a ULID, which the graph keeps
-- verbatim and never derives), installing the very "rebuild re-keyed a node"
-- defect this slice removes. Measured on the repo's own PGlite drill (#15735
-- review).
--
-- The value is the row's `url` — NOT the deterministic derivation. A pre-#15735
-- `SourceCreated` already names its identity (`id = <source key>`, and the
-- source key is the url), and the graph's heal stamps that same url onto an
-- id-less node, so `id = url` reproduces exactly the identity the record and
-- the graph both hold. That also keeps `node_key = id` TRUE for every row this
-- step touches (their `node_key` is already the url), which is why this is a
-- backfill rather than a key move — the cascade in steps 4-5 exists for a store
-- that somehow disagrees, and is a no-op on the shape this file reasons about.
--
-- Idempotent by the predicate alone: a second apply finds no id-less row.
UPDATE public.source
   SET id = coalesce(url, canonical_url)
 WHERE (id IS NULL OR id = '')
   AND coalesce(url, canonical_url) IS NOT NULL
   AND coalesce(url, canonical_url) <> '';

-- ── 2. Pre-flight: name the conditions this contract cannot satisfy ─────────
-- Each of these would otherwise fail later inside `ADD CONSTRAINT` with a
-- Postgres message that says nothing about the cause.
DO $$
DECLARE
    idless      bigint;
    url_less    bigint;
    dup_ids     bigint;
    stale_ident bigint;
BEGIN
    SELECT count(*) INTO idless
      FROM public.source
     WHERE id IS NULL OR id = '';
    IF idless > 0 THEN
        RAISE EXCEPTION
            'record_source_id_key: % public.source row(s) carry no usable `id` '
            'after the backfill. The (Source -> id) contract cannot be satisfied '
            'for them (#15735). Replay them from a journal that carries the key, '
            'or delete those derived rows, then re-apply.', idless
            USING ERRCODE = 'raise_exception';
    END IF;

    -- `url IS NOT NULL` is re-pinned below and every by-url reader resolves it,
    -- so a url-less row cannot satisfy the contract and this file will not
    -- invent a spelling for it.
    SELECT count(*) INTO url_less
      FROM public.source
     WHERE url IS NULL OR url = '';
    IF url_less > 0 THEN
        RAISE EXCEPTION
            'record_source_id_key: % public.source row(s) carry no `url`. '
            '`url` stays NOT NULL (it is the lookup property every by-url '
            'reader resolves).', url_less
            USING ERRCODE = 'raise_exception';
    END IF;

    -- Two rows of one graph sharing an `id` cannot both survive: `id` is the
    -- identity, and the derivation is a function of the canonical url, so this
    -- is the URL-VARIANT duplicate population #5012 folds on the graph side.
    -- Refuse rather than pick a survivor — the record cannot know which row's
    -- edges are the ones a reader meant.
    SELECT count(*) INTO dup_ids
      FROM (SELECT org_id, graph_id, id
              FROM public.source
             GROUP BY org_id, graph_id, id
            HAVING count(*) > 1) AS d;
    IF dup_ids > 0 THEN
        RAISE EXCEPTION
            'record_source_id_key: % (org_id, graph_id, id) group(s) hold more '
            'than one public.source row. `id` is becoming the identity, so this '
            'is a duplicate-identity shape and this migration will not pick a '
            'survivor. Coalesce the rows deliberately (tools/source_dedup_report'
            '.py is the graph-side twin), then re-apply.', dup_ids
            USING ERRCODE = 'raise_exception';
    END IF;

    -- The OLD key must be present for every row, or the cascade below has
    -- nothing to join on.
    SELECT count(*) INTO stale_ident
      FROM public.source
     WHERE node_key IS NULL OR node_key = '';
    IF stale_ident > 0 THEN
        RAISE EXCEPTION
            'record_source_id_key: % public.source row(s) carry no `node_key`, '
            'so the re-key has no source coordinate to move from.', stale_ident
            USING ERRCODE = 'raise_exception';
    END IF;
END $$;

-- ── 3. DROP the old key pin BEFORE anything moves ──────────────────────────
-- ⛔ ORDER IS LOAD-BEARING, and this is the bug the earlier cut shipped: the old
-- pin is `CHECK (url IS NOT NULL AND node_key = url)`, so step 5's
-- `SET node_key = id` VIOLATES it and the migration aborts on the first real
-- row. It is re-declared against the new key in step 6, so the table is unpinned
-- only WITHIN this file.
ALTER TABLE public.source
    DROP CONSTRAINT IF EXISTS chk_source_node_key_is_contract_key;

-- ── 4. Identity parents for the NEW keys ───────────────────────────────────
-- The `(org_id, graph_id, node_label, node_key)` FK on `source` and on both
-- `relation` endpoints points HERE, so the parent rows must exist before any
-- child key moves. Idempotent (`ON CONFLICT DO NOTHING`): a row already keyed by
-- its id has its parent already.
INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
SELECT s.org_id, s.graph_id, 'Source', s.id FROM public.source s
 ON CONFLICT DO NOTHING;

-- ── 5. Incident relation endpoints follow the key ──────────────────────────
-- Both halves. An edge whose endpoint is a re-keyed Source must name the key the
-- node row will have, or `rebuild_from_record` wires the edge to a node that is
-- no longer there. Scoped to rows whose `node_key` still differs from the id, so
-- a second apply is a no-op.
UPDATE public.relation r
   SET src_key = s.id
  FROM public.source s
 WHERE r.src_label = 'Source'
   AND r.org_id = s.org_id AND r.graph_id = s.graph_id
   AND r.src_key = s.node_key AND s.node_key <> s.id;

UPDATE public.relation r
   SET tgt_key = s.id
  FROM public.source s
 WHERE r.tgt_label = 'Source'
   AND r.org_id = s.org_id AND r.graph_id = s.graph_id
   AND r.tgt_key = s.node_key AND s.node_key <> s.id;

-- ── 5b. Re-key the node rows themselves ────────────────────────────────────
UPDATE public.source SET node_key = id WHERE node_key <> id;

-- ── 6. Drop the identity rows the old keys left behind ─────────────────────
-- Only rows nothing references any more: the node row moved to its id, and every
-- relation endpoint followed in step 5. A leftover would be a url that still
-- resolves to a node which no longer claims it.
DELETE FROM public.node_identity ni
 WHERE ni.node_label = 'Source'
   AND NOT EXISTS (
         SELECT 1 FROM public.source s
          WHERE s.org_id = ni.org_id AND s.graph_id = ni.graph_id
            AND s.node_key = ni.node_key)
   AND NOT EXISTS (
         SELECT 1 FROM public.relation r
          WHERE r.org_id = ni.org_id AND r.graph_id = ni.graph_id
            AND ((r.src_label = 'Source' AND r.src_key = ni.node_key)
              OR (r.tgt_label = 'Source' AND r.tgt_key = ni.node_key)));

-- ── 7. The contract itself: node_identity's generated CASE ─────────────────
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
            WHEN 'Source'  THEN 'id'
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
    'Interface E: the canonical node key per label (Point=id, Event=id since #15734, Subject/Object=id since #9881, Source=id since #15735, Session=id). A foreign key in this schema is (node_label, node_key), never a bare id (#7955). The key is IMMUTABLE for every label; a url or a name is a mutable natural key resolved to its id (#3590, #5012), never an identity. The ~9,700 legacy ids are OPAQUE AND VALID and are NOT normalised here (W1b, P2/P1-severe per #7955 §1.4).';

-- ── 8. The per-table pin, re-declared against the new key ──────────────────
-- BOTH halves stay, and each closes a different fail-open shape:
--   * `id IS NOT NULL` — a bare `node_key = id` is NULL (not FALSE) when `id`
--     is NULL and would be silently satisfied (the shape #8179 P1 closed);
--   * `url IS NOT NULL` — `url` is the LOOKUP property every by-url reader
--     (`_source_key_resolution`, the graph's `MATCH (s:Source {url: …})`
--     family) resolves, so a url-less row is a row half the read surface cannot
--     find. It is no longer pinned EQUAL to the key: that was the pin that made
--     an immutable `id` and a mutable `url` impossible to hold on one row.
ALTER TABLE public.source
    DROP CONSTRAINT IF EXISTS chk_source_node_key_is_contract_key,
    ADD CONSTRAINT chk_source_node_key_is_contract_key CHECK (
        id IS NOT NULL AND url IS NOT NULL AND node_key = id
    );

-- ── 9. `canonical_url` stays a NON-KEY lookup index ────────────────────────
-- Re-declared here so this file names the whole post-change contract (the index
-- itself was created by `20261025000002_record_source_canonical_index.sql`, and
-- `IF NOT EXISTS` makes this a no-op on a store that already has it). It is
-- deliberately NOT unique and NOT the primary key: several rows may share a
-- canonical form (the URL-variant duplicate population #5012 folds on the graph
-- side), and `_source_key_resolution` breaks that tie by `node_key` COLLATE "C"
-- — the graph's own byte-order answer.
CREATE INDEX IF NOT EXISTS idx_source_canonical_scope
    ON public.source (org_id, graph_id, canonical_url);
