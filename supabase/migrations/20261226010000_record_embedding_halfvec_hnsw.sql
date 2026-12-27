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

-- #5004 allows arbitrary finite float32 inputs. Normalize before quantizing
-- to preserve direction at both extremes. An underflow to zero would silently
-- remove a nonzero vector from cosine HNSW. SQL avoids subtransactions during
-- parallel builds. The fixed search_path prevents inlining the indexed call.
CREATE OR REPLACE FUNCTION public.record_embedding_halfvec(v public.vector(384))
RETURNS public.halfvec
LANGUAGE sql
IMMUTABLE
STRICT
PARALLEL SAFE
SET search_path = pg_catalog, public
AS $$
    SELECT public.l2_normalize(v)::public.halfvec(384);
$$;

COMMENT ON FUNCTION public.record_embedding_halfvec(public.vector) IS
    'Normalize before half-precision cosine indexing to prevent overflow and underflow. Rerank with the original float32 vector.';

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
