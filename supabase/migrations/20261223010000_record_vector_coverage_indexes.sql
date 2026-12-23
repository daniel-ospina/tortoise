-- ============================================================================
-- Migration 20261223010000: Partial btree indexes for record_vector coverage
-- ----------------------------------------------------------------------------
-- WHY THIS MIGRATION EXISTS
-- =========================
-- Measured on live-v4 (public.point = 3.17 GB / 338k rows, shared_buffers =
-- 256 MB): `record_vector._record_vector_count()` executes
--   SELECT count(*) FROM public.<table> AS t
--   WHERE t.org_id = $1 AND t.graph_id = $2 AND t.embedding_vec IS NOT NULL
-- under a ~166 ms statement_timeout (500 ms read budget / 3). Without a partial
-- btree index matching `WHERE embedding_vec IS NOT NULL`, PostgreSQL falls back
-- to full-table sequential scans (5,103 ms on point, 1,154 ms on event, 867 ms
-- on object) — causing `record_vector.coverage()` to time out, mark coverage
-- unverified, and decline pgvector on every worker process (measured
-- `idx_point_embedding_vec_hnsw` lifetime `idx_scan = 3`).
--
-- DESIGN
-- ======
-- Every key and partial predicate (`org_id`, `graph_id`, `document_kind`,
-- `embedding_vec IS NOT NULL`, `is_operator IS TRUE`, `op_type IS NOT NULL`) is
-- built-in / LEAKPROOF, so `tortoise_record_app` (NOBYPASSRLS) hits an
-- Index-Only Scan in single-digit ms. Transactional build (`CREATE INDEX IF NOT
-- EXISTS`), re-apply safe, zero table rewrite, leaves existing HNSW indexes
-- untouched.
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '60s';

-- Declare the pgvector extension dependency explicitly (idempotent no-op on
-- Postgres where 20261109000001 already enabled it, and signals the PGlite
-- schema-drill harness to skip this vector-dependent migration like the
-- earlier embedding_vec migrations).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE INDEX IF NOT EXISTS idx_point_vector_coverage
    ON public.point (org_id, graph_id)
    WHERE embedding_vec IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_point_operator_vector_coverage
    ON public.point (org_id, graph_id)
    WHERE embedding_vec IS NOT NULL AND (is_operator IS TRUE OR op_type IS NOT NULL);

CREATE INDEX IF NOT EXISTS idx_object_vector_coverage
    ON public.object (org_id, graph_id)
    WHERE embedding_vec IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_event_vector_coverage
    ON public.event (org_id, graph_id)
    WHERE embedding_vec IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_source_vector_coverage
    ON public.source (org_id, graph_id, document_kind)
    WHERE embedding_vec IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_subject_vector_coverage
    ON public.subject (org_id, graph_id)
    WHERE embedding_vec IS NOT NULL;
