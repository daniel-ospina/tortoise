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
-- Apply it with psql (the guard below uses psql `\if`/`\gset`, because
-- `CREATE INDEX CONCURRENTLY` cannot run inside a transaction block or a DO
-- block):
--
--   psql "$DATABASE_URL" -f supabase/optional/pg_search_bm25_indexes.sql
--
-- The script is idempotent and guarded: on a database without pg_search it
-- raises a NOTICE and creates nothing. The application itself also falls back
-- to `tsvector` with the declared reason
-- `pg_search_unavailable_fallback_tsvector` if these indexes/extension are
-- absent (including ParadeDB's `XX000` "could not determine the index to use
-- for this query" panic when pg_search is installed without these indexes), so
-- opting in never turns a keyword read into an error.
--
-- Index contract matched by tortoise/record_lexical.py::pg_search_statement:
--   * row identity: the table primary key is `(org_id, graph_id, node_key)`
--     (`20261012000001`/`20261012000003`); `node_key` ALONE is not a row
--     identity.
--   * `key_field` is deprecated and ignored since ParadeDB v0.26.0. The
--     `WITH (key_field = 'node_key')` clause is retained only so this script
--     also parses on the v0.26.x line named above; newer ParadeDB may omit it.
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
-- ⛔ THE TIMEOUTS, CONCURRENT BUILDS AND THE `ANALYZE`s ARE LOAD-BEARING.
-- ParadeDB >= v0.26.0 supports `CREATE INDEX CONCURRENTLY ... USING bm25`
-- (v0.26.0 changelog: concurrent builds no longer fail on PG 15/16 under
-- writes), so each index builds WITHOUT blocking writes and WITHOUT wrapping
-- all five builds in one transaction. `SET statement_timeout = '30min'` bounds
-- each build (operators can adjust it or `PGOPTIONS` for a larger corpus);
-- `SET lock_timeout = '5s'` bounds lock acquisition only, not the build. A
-- cancelled/failed CONCURRENTLY build leaves an INVALID index under the same
-- name — check `pg_index.indisvalid`, DROP it, and re-run (IF NOT EXISTS would
-- otherwise skip the invalid index). `ANALYZE` is what makes the planner's
-- statistics honest — measured in `20261206000001_record_text_search_index.sql`:
-- an index with stale stats is SLOWER than no index until the first
-- autoanalyze, so the statistics are built here, once, per table, with the index.
-- ============================================================================

SELECT CASE WHEN EXISTS (
    SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_search'
) THEN 'true' ELSE 'false' END AS pg_search_installed \gset

\if :pg_search_installed
    SET lock_timeout = '5s';
    SET statement_timeout = '30min';

    -- Point: content ∪ search_keys ∪ quote ∪ the #15708 alias mirror.
    CREATE INDEX CONCURRENTLY IF NOT EXISTS point_text_bm25_14000
    ON public.point
    USING bm25 (
        node_key,
        content,
        search_keys,
        quote,
        ((props ->> '_aliasText')::pdb.simple('alias=point_alias_text'))
    )
    WITH (key_field = 'node_key');
    ANALYZE public.point;

    -- Object: name ∪ title ∪ canonical_name ∪ alias mirror.
    CREATE INDEX CONCURRENTLY IF NOT EXISTS object_text_bm25_14000
    ON public.object
    USING bm25 (
        node_key,
        name,
        title,
        canonical_name,
        ((props ->> '_aliasText')::pdb.simple('alias=object_alias_text'))
    )
    WITH (key_field = 'node_key');
    ANALYZE public.object;

    -- Subject: name ∪ alias mirror.
    CREATE INDEX CONCURRENTLY IF NOT EXISTS subject_text_bm25_14000
    ON public.subject
    USING bm25 (
        node_key,
        name,
        ((props ->> '_aliasText')::pdb.simple('alias=subject_alias_text'))
    )
    WITH (key_field = 'node_key');
    ANALYZE public.subject;

    -- Event: subject ∪ name.
    CREATE INDEX CONCURRENTLY IF NOT EXISTS event_text_bm25_14000
    ON public.event
    USING bm25 (
        node_key,
        subject,
        name
    )
    WITH (key_field = 'node_key');
    ANALYZE public.event;

    -- Source / Document: _search_text (the D10 document_kind partition is a
    -- WHERE predicate in the query, applied before LIMIT).
    CREATE INDEX CONCURRENTLY IF NOT EXISTS source_text_bm25_14000
    ON public.source
    USING bm25 (
        node_key,
        _search_text
    )
    WITH (key_field = 'node_key');
    ANALYZE public.source;

    RESET statement_timeout;
    RESET lock_timeout;
\else
    DO $$
    BEGIN
        RAISE NOTICE 'pg_search extension is not installed — skipping optional BM25 indexes (#14000)';
    END $$;
\endif
