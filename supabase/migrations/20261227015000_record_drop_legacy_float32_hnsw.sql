-- #17475 contract. Drop the five legacy float32 HNSW indexes after the
-- halfvec(384) expression HNSW indexes (20261226010000) and halfvec reader
-- (PR #17479) are live and verified in production. Keep every embedding_vec
-- vector(384) column intact for exact float32 reranking and
-- score_record_dense_similarity, and leave idx_concept_embedding_vec_hnsw
-- untouched.
--
-- On a populated database, you may pre-drop the five legacy indexes in
-- autocommit outside the Supabase migration transaction to avoid a brief
-- ACCESS EXCLUSIVE table lock while unlinking each index. Before running any
-- concurrent drop, run the exact replacement AND legacy target catalog checks
-- from the DO block below (verifying all five valid, ready, non-partial
-- public halfvec_cosine_ops HNSW expression indexes AND confirming each
-- existing legacy target name is a non-partial public hnsw vector_cosine_ops
-- index on embedding_vec of its expected table):
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_point_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_event_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_object_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_source_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_subject_embedding_vec_hnsw;
--
-- Re-apply is idempotent (DROP INDEX IF EXISTS), and the preflight guard
-- fails closed if public.record_embedding_halfvec(public.vector) or any of
-- the five replacement halfvec HNSW indexes is missing, invalid, or does not
-- match the exact canonical expression HNSW cosine index definition, or if
-- any existing relation carrying one of the five legacy target names does not
-- match the expected legacy float32 HNSW index definition.

-- Declare the pgvector dependency explicitly (idempotent no-op on Postgres
-- where 20261109000001 already enabled it, and signals the PGlite schema-drill
-- harness to skip this vector-dependent migration).
CREATE EXTENSION IF NOT EXISTS vector;

DO $$
DECLARE
    saved_search_path text := pg_catalog.current_setting('search_path');
    missing_or_invalid text[];
    unexpected_targets text[];
BEGIN
    IF pg_catalog.to_regprocedure('public.record_embedding_halfvec(public.vector)') IS NULL THEN
        RAISE EXCEPTION
            '#17475 contract refused: public.record_embedding_halfvec(public.vector) is absent — apply 20261226010000 before dropping legacy float32 HNSW indexes';
    END IF;

    -- Fix search_path to pg_catalog so pg_get_expr always schema-qualifies
    -- non-catalog functions and types identically across caller search_paths.
    PERFORM pg_catalog.set_config('search_path', 'pg_catalog', true);

    SELECT pg_catalog.array_agg(req.halfvec_idx ORDER BY req.halfvec_idx)
      INTO missing_or_invalid
      FROM (
          VALUES
              ('point',   'idx_point_embedding_vec_halfvec_hnsw'),
              ('event',   'idx_event_embedding_vec_halfvec_hnsw'),
              ('object',  'idx_object_embedding_vec_halfvec_hnsw'),
              ('source',  'idx_source_embedding_vec_halfvec_hnsw'),
              ('subject', 'idx_subject_embedding_vec_halfvec_hnsw')
      ) AS req(tbl_name, halfvec_idx)
     WHERE NOT EXISTS (
          SELECT 1
            FROM pg_catalog.pg_index ix
            JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
            JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_catalog.pg_am am ON am.oid = i.relam
            JOIN pg_catalog.pg_opclass opc ON opc.oid = ix.indclass[0]
            JOIN pg_catalog.pg_namespace opcn ON opcn.oid = opc.opcnamespace
           WHERE n.nspname = 'public'
             AND t.relname = req.tbl_name
             AND i.relname = req.halfvec_idx
             AND ix.indisvalid
             AND ix.indisready
             AND ix.indpred IS NULL
             AND am.amname = 'hnsw'
             AND opcn.nspname = 'public'
             AND opc.opcname = 'halfvec_cosine_ops'
             AND pg_catalog.pg_get_expr(ix.indexprs, ix.indrelid)
                 = '(public.record_embedding_halfvec(embedding_vec))::public.halfvec(384)'
      );

    PERFORM pg_catalog.set_config('search_path', saved_search_path, true);

    IF missing_or_invalid IS NOT NULL THEN
        RAISE EXCEPTION
            '#17475 contract refused: required valid halfvec HNSW index(es) missing or invalid: %',
            pg_catalog.array_to_string(missing_or_invalid, ', ');
    END IF;

    -- Refuse unexpected existing relations carrying any of the five legacy
    -- drop-target names before the first DROP INDEX runs. Absent targets
    -- remain allowed so pre-dropped concurrent runs and re-applies stay
    -- idempotent.
    SELECT pg_catalog.array_agg(req.legacy_idx ORDER BY req.legacy_idx)
      INTO unexpected_targets
      FROM (
          VALUES
              ('point',   'idx_point_embedding_vec_hnsw'),
              ('event',   'idx_event_embedding_vec_hnsw'),
              ('object',  'idx_object_embedding_vec_hnsw'),
              ('source',  'idx_source_embedding_vec_hnsw'),
              ('subject', 'idx_subject_embedding_vec_hnsw')
      ) AS req(tbl_name, legacy_idx)
      JOIN pg_catalog.pg_class i ON i.relname = req.legacy_idx
      JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
     WHERE n.nspname = 'public'
       AND NOT EXISTS (
           SELECT 1
             FROM pg_catalog.pg_index ix
             JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
             JOIN pg_catalog.pg_attribute a
               ON a.attrelid = t.oid
              AND a.attnum = ix.indkey[0]
             JOIN pg_catalog.pg_am am ON am.oid = i.relam
             JOIN pg_catalog.pg_opclass opc ON opc.oid = ix.indclass[0]
             JOIN pg_catalog.pg_namespace opcn ON opcn.oid = opc.opcnamespace
            WHERE ix.indexrelid = i.oid
              AND t.relname = req.tbl_name
              AND ix.indpred IS NULL
              AND am.amname = 'hnsw'
              AND opcn.nspname = 'public'
              AND opc.opcname = 'vector_cosine_ops'
              AND a.attname = 'embedding_vec'
       );

    IF unexpected_targets IS NOT NULL THEN
        RAISE EXCEPTION
            '#17475 contract refused: target index(es) do not match legacy float32 HNSW definition: %',
            pg_catalog.array_to_string(unexpected_targets, ', ');
    END IF;
END $$;

DROP INDEX IF EXISTS public.idx_point_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_event_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_object_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_source_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_subject_embedding_vec_hnsw;
