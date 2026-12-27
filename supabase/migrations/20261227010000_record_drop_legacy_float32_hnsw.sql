-- #17475 contract. Drop the five legacy float32 HNSW indexes after the
-- halfvec(384) expression HNSW indexes (20261226010000) and halfvec reader
-- (PR #17479) are live and verified in production. Keep every embedding_vec
-- vector(384) column intact for exact float32 reranking and
-- score_record_dense_similarity, and leave idx_concept_embedding_vec_hnsw
-- untouched.
--
-- On a populated database, you may pre-drop the five legacy indexes in
-- autocommit outside the Supabase migration transaction to avoid a brief
-- ACCESS EXCLUSIVE table lock while unlinking each index:
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_point_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_event_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_object_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_source_embedding_vec_hnsw;
-- DROP INDEX CONCURRENTLY IF EXISTS public.idx_subject_embedding_vec_hnsw;
--
-- Re-apply is idempotent (DROP INDEX IF EXISTS), and the preflight guard
-- fails closed if public.record_embedding_halfvec(public.vector) or any of
-- the five replacement halfvec HNSW indexes is missing, invalid, or does not
-- match the expression HNSW cosine index definition.

-- Declare the pgvector dependency explicitly (idempotent no-op on Postgres
-- where 20261109000001 already enabled it, and signals the PGlite schema-drill
-- harness to skip this vector-dependent migration).
CREATE EXTENSION IF NOT EXISTS vector;

DO $$
DECLARE
    missing_or_invalid text[];
BEGIN
    IF to_regprocedure('public.record_embedding_halfvec(public.vector)') IS NULL THEN
        RAISE EXCEPTION
            '#17475 contract refused: public.record_embedding_halfvec(public.vector) is absent — apply 20261226010000 before dropping legacy float32 HNSW indexes';
    END IF;

    SELECT array_agg(req.idx_name ORDER BY req.idx_name)
      INTO missing_or_invalid
      FROM (
          VALUES
              ('point',   'idx_point_embedding_vec_halfvec_hnsw'),
              ('event',   'idx_event_embedding_vec_halfvec_hnsw'),
              ('object',  'idx_object_embedding_vec_halfvec_hnsw'),
              ('source',  'idx_source_embedding_vec_halfvec_hnsw'),
              ('subject', 'idx_subject_embedding_vec_halfvec_hnsw')
      ) AS req(tbl_name, idx_name)
     WHERE NOT EXISTS (
          SELECT 1
            FROM pg_catalog.pg_index ix
            JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
            JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
            JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
           WHERE n.nspname = 'public'
             AND t.relname = req.tbl_name
             AND i.relname = req.idx_name
             AND ix.indisvalid
             AND ix.indisready
             AND ix.indpred IS NULL
             AND pg_catalog.pg_get_indexdef(i.oid) ILIKE '%USING hnsw%'
             AND pg_catalog.pg_get_indexdef(i.oid) ILIKE '%record_embedding_halfvec(embedding_vec)%'
             AND pg_catalog.pg_get_indexdef(i.oid) ILIKE '%halfvec(384)%'
             AND pg_catalog.pg_get_indexdef(i.oid) ILIKE '%halfvec_cosine_ops%'
      );

    IF missing_or_invalid IS NOT NULL THEN
        RAISE EXCEPTION
            '#17475 contract refused: required valid halfvec HNSW index(es) missing or invalid: %',
            array_to_string(missing_or_invalid, ', ');
    END IF;
END $$;

DROP INDEX IF EXISTS public.idx_point_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_event_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_object_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_source_embedding_vec_hnsw;
DROP INDEX IF EXISTS public.idx_subject_embedding_vec_hnsw;
