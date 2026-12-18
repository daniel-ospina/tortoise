-- #9710 — the `:Source` stub-completion discriminator as a record COLUMN
--
-- `projection/entities.py::_upsert_source` suppresses the CREATOR-ONLY `ON
-- CREATE` defaults (`version = 1`, `externalId = ''`) with
-- `CASE WHEN $stub_completion THEN NULL … END` for a record that COMPLETES a
-- stub instead of creating a Source (#5097, `sdk._materialize_session_source`
-- is its only producer). `public.source` had NO column carrying that fact: the
-- journal payload key `_stub_completion` is listed in
-- `record_projection._RECORD_ONLY_KEYS` (so it never reaches the `props` tail
-- or the graph node — #5097 review P2), which left a record-sourced rebuild
-- unable to tell a stub completion from a creator and applying the fold's
-- defaults would fabricate `version=1` / `externalId=''` on a node the live
-- fold leaves bare.
--
-- This column records the discriminator the journal payload ALREADY carries,
-- so `cache_projection`'s per-label `ON CREATE` rule (#9710) can decide from
-- the row. It is a RECORD-ONLY column: `cache_projection._TABLE_BOOKKEEPING`
-- classifies it as bookkeeping so it never becomes a `:Source` property.
--
-- FALSE is an `_upsert_source` creator (`record_projection` writes it for a
-- `SourceCreated` record that does not state `_stub_completion`); TRUE is a
-- capture stub completion; NULL means "not stated" (rows written before this
-- migration, and rows from the other writer — `DocumentCreated`, whose live
-- clause does not carry the `_upsert_source` creator-only defaults).
ALTER TABLE public.source
  ADD COLUMN IF NOT EXISTS stub_completion boolean;

COMMENT ON COLUMN public.source.stub_completion IS
  'The capture-stub completion discriminator (#9710 / #5097): TRUE when the '
  'record completes a stub (suppresses the fold''s creator-only ON CREATE '
  'defaults version=1 and the empty externalId), FALSE for a creator, NULL '
  'when the writer did not state it (legacy rows, DocumentCreated). '
  'Record-only: never a :Source node property. FALSE=upsert-source creator, '
  'TRUE=capture stub completion, NULL=not stated.';
