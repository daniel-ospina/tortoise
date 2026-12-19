-- ============================================================================
-- OPTIONAL — ParadeDB pg_search BM25 keyword-leg indexes (#14000)
-- ----------------------------------------------------------------------------
-- ⛔ NOT A MIGRATION. Do NOT move this file into supabase/migrations/: standard
-- PostgreSQL 17 / Supabase does NOT ship ParadeDB's pg_search extension, and an
-- unguarded `CREATE EXTENSION pg_search` would fail every deployment without
-- the extension's shared library. The shipped keyword leg is built-in
-- `tsvector` + GIN (`tortoise/record_lexical.py`), which needs no extension.
--
-- Apply this file ONLY on a database that already has ParadeDB `pg_search`
-- (v0.26.x verified) installed, and then opt in on the application:
--
--   TORTOISE_RECORD_LEXICAL_ENGINE=pg_search
--
-- The script is idempotent and guarded: on a database without pg_search it
-- raises a NOTICE and creates nothing. The application itself also falls back
-- to `tsvector` with the declared reason
-- `pg_search_unavailable_fallback_tsvector` if these indexes/extension are
-- absent, so opting in never turns a keyword read into an error.
--
-- Index contract matched by tortoise/record_lexical.py::pg_search_statement:
--   * key_field = node_key (the table's primary row identity)
--   * query form: t.node_key @@@ paradedb.parse(<terms>, lenient => true)
--   * score form: paradedb.score(t.node_key)
-- `USING bm25` is ParadeDB's backwards-compatible alias for `USING paradedb`.
--
-- ⛔ THE `(props ->> '_aliasText')` EXPRESSION MUST CARRY A TOKENIZER CAST WITH
-- AN ALIAS. ParadeDB's expression-index parser rejects a bare text expression:
-- v0.26.8's `extract_field_attributes` panics with `indexed expression requires
-- a tokenizer cast with an alias: (props ->> '_aliasText')`, and v0.28's docs
-- state the same rule (`((expr)::pdb.simple('alias=<name>'))`). Without the cast
-- the FIRST `CREATE INDEX` aborts and the opt-in deployment never gets its BM25
-- indexes. The alias is only used at index build time: `paradedb.parse` with
-- `lenient => true` matches across every indexed field, so the shipped query
-- does not name the alias.
--
-- ⛔ THE TIMEOUTS AND THE `ANALYZE`s ARE LOAD-BEARING, NOT TIDINESS.
-- `SET LOCAL` is a no-op outside a transaction block (`WARNING: SET LOCAL can
-- only be used in transaction blocks`), so the DDL runs inside an explicit
-- `BEGIN`/`COMMIT` where the lock/statement timeouts actually bound index
-- creation. `ANALYZE` is what makes the planner's statistics honest — measured
-- in `20261206000001_record_text_search_index.sql`: an index with stale stats
-- is SLOWER than no index until the first autoanalyze, so the statistics are
-- built here, once, with the index.
-- ============================================================================
BEGIN;
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_search') THEN
        RAISE NOTICE 'pg_search extension is not installed — skipping optional BM25 indexes (#14000)';
        RETURN;
    END IF;

    -- Point: content ∪ search_keys ∪ quote ∪ the #15708 alias mirror.
    EXECUTE $ddl$
        CREATE INDEX IF NOT EXISTS point_text_bm25_14000
        ON public.point
        USING bm25 (
            node_key,
            content,
            search_keys,
            quote,
            ((props ->> '_aliasText')::pdb.simple('alias=point_alias_text'))
        )
        WITH (key_field = 'node_key')
    $ddl$;

    -- Object: name ∪ title ∪ canonical_name ∪ alias mirror.
    EXECUTE $ddl$
        CREATE INDEX IF NOT EXISTS object_text_bm25_14000
        ON public.object
        USING bm25 (
            node_key,
            name,
            title,
            canonical_name,
            ((props ->> '_aliasText')::pdb.simple('alias=object_alias_text'))
        )
        WITH (key_field = 'node_key')
    $ddl$;

    -- Subject: name ∪ alias mirror.
    EXECUTE $ddl$
        CREATE INDEX IF NOT EXISTS subject_text_bm25_14000
        ON public.subject
        USING bm25 (
            node_key,
            name,
            ((props ->> '_aliasText')::pdb.simple('alias=subject_alias_text'))
        )
        WITH (key_field = 'node_key')
    $ddl$;

    -- Event: subject ∪ name.
    EXECUTE $ddl$
        CREATE INDEX IF NOT EXISTS event_text_bm25_14000
        ON public.event
        USING bm25 (
            node_key,
            subject,
            name
        )
        WITH (key_field = 'node_key')
    $ddl$;

    -- Source / Document: _search_text (the D10 document_kind partition is a
    -- WHERE predicate in the query, applied before LIMIT).
    EXECUTE $ddl$
        CREATE INDEX IF NOT EXISTS source_text_bm25_14000
        ON public.source
        USING bm25 (
            node_key,
            _search_text
        )
        WITH (key_field = 'node_key')
    $ddl$;

    -- Planner statistics — see the header: an index without stats is slower
    -- than no index until the first autoanalyze (`20261206000001`).
    ANALYZE public.point;
    ANALYZE public.object;
    ANALYZE public.subject;
    ANALYZE public.event;
    ANALYZE public.source;
END $$;
COMMIT;
