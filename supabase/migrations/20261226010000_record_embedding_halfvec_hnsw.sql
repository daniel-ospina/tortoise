-- #17475 expand. Keep the vector(384) columns and their HNSW indexes for rollback.
-- Before deploying to a populated database, run the extension, function and
-- COMMENT statements below first. Then run each of these separately in
-- autocommit, outside the Supabase migration transaction:
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_point_embedding_vec_halfvec_hnsw ON public.point USING hnsw ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_event_embedding_vec_halfvec_hnsw ON public.event USING hnsw ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_object_embedding_vec_halfvec_hnsw ON public.object USING hnsw ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_source_embedding_vec_halfvec_hnsw ON public.source USING hnsw ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_subject_embedding_vec_halfvec_hnsw ON public.subject USING hnsw ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
-- Verify pg_index.indisvalid and pg_get_indexdef for all five before applying
-- the migration. Repair failed concurrent builds first: IF NOT EXISTS checks
-- names only. Prebuilding avoids a blocking rebuild, though even the no-op
-- DDL briefly needs a table lock. Fresh installations build transactionally.

CREATE EXTENSION IF NOT EXISTS vector;

-- #5004 allows arbitrary finite float32 inputs. Only on overflow rescale
-- before quantizing: cosine is scale invariant. Keep names restore-safe
-- under pg_restore's empty search_path.
CREATE OR REPLACE FUNCTION public.record_embedding_halfvec(v public.vector(384))
RETURNS public.halfvec
LANGUAGE plpgsql
IMMUTABLE STRICT PARALLEL SAFE
AS $$
BEGIN
    RETURN v::public.halfvec(384);
EXCEPTION
    WHEN numeric_value_out_of_range OR data_exception THEN
        BEGIN
            RETURN public.l2_normalize(v)::public.halfvec(384);
        EXCEPTION
            WHEN OTHERS THEN
                RETURN NULL;
        END;
END;
$$;

COMMENT ON FUNCTION public.record_embedding_halfvec(public.vector) IS
    'Half-precision cosine candidates only. Normalize overflow, omit unrepresentable inputs, and rerank using the original vector.';

-- Function return types lose their dimension modifier. Restore it here and
-- in the matching ORDER BY so pgvector can build and use each HNSW index.
CREATE INDEX IF NOT EXISTS idx_point_embedding_vec_halfvec_hnsw
    ON public.point USING hnsw
    ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_event_embedding_vec_halfvec_hnsw
    ON public.event USING hnsw
    ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_object_embedding_vec_halfvec_hnsw
    ON public.object USING hnsw
    ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_source_embedding_vec_halfvec_hnsw
    ON public.source USING hnsw
    ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);

CREATE INDEX IF NOT EXISTS idx_subject_embedding_vec_halfvec_hnsw
    ON public.subject USING hnsw
    ((public.record_embedding_halfvec(embedding_vec)::public.halfvec(384)) public.halfvec_cosine_ops);
