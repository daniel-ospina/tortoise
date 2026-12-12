-- ============================================================================
-- Migration 20261212000010: SKOS ConceptScheme & Concept foundation (#15781)
-- ----------------------------------------------------------------------------
-- Parent epic: #15705 (Unified SKOS ConceptScheme & Concept taxonomy).
-- Additive-only Phase 1 foundation:
--   1. public.concept_scheme — Scheme containers (kind / topic) with
--      per-scheme governance_mode IN ('open', 'governed', 'locked').
--   2. public.node_identity — Extends node_label CHECK and key_property CASE
--      with 'Concept' -> 'id' while preserving all existing canonical labels.
--   3. public.concept — Canonical Concept rows (status, origin, pack_id,
--      behavior jsonb, alt_labels jsonb + GIN, pref_label B-tree, and
--      conditional pgvector embedding_vec + HNSW when vector is installed).
--   4. public.prevent_broader_cycle() — BEFORE INSERT OR UPDATE trigger on
--      public.relation enforcing DAG acyclicity on rel_type = 'BROADER'.
--   5. Tenant-isolated RLS + grants matching the existing record layer.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.concept_scheme (
    org_id          text NOT NULL,
    graph_id        text NOT NULL,
    id              text NOT NULL CHECK (id <> ''),
    slug            text NOT NULL CHECK (slug <> ''),
    role            text NOT NULL CHECK (role IN ('kind', 'topic')),
    governance_mode text NOT NULL DEFAULT 'open'
                    CHECK (governance_mode IN ('open', 'governed', 'locked')),
    title           text NOT NULL,
    description     text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, graph_id, id),
    UNIQUE (org_id, graph_id, slug),
    FOREIGN KEY (org_id, graph_id)
        REFERENCES public.graphs (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_concept_scheme_slug
    ON public.concept_scheme (org_id, graph_id, slug);
CREATE INDEX IF NOT EXISTS idx_concept_scheme_role
    ON public.concept_scheme (org_id, graph_id, role);

-- ── Extend node_identity for 'Concept' -> 'id' ─────────────────────────────
-- Drop whichever node_label CHECK constraint currently sits on node_identity
-- (the initial migration left it unnamed -> node_identity_node_label_check),
-- then re-declare both the CHECK and the generated key_property CASE with all
-- 6 existing labels preserved alongside 'Concept'.
DO $$
DECLARE
    _c record;
BEGIN
    FOR _c IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.node_identity'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%node_label%'
    LOOP
        EXECUTE format('ALTER TABLE public.node_identity DROP CONSTRAINT %I', _c.conname);
    END LOOP;
END $$;

ALTER TABLE public.node_identity
    ADD CONSTRAINT node_identity_node_label_check
    CHECK (node_label IN (
        'Point', 'Event', 'Subject', 'Object', 'Source', 'Session', 'Concept'
    ));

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
            WHEN 'Concept' THEN 'id'
        END) STORED;

-- ── SKOS Concept table ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS public.concept (
    org_id        text NOT NULL,
    graph_id      text NOT NULL,
    node_key      text NOT NULL,
    node_label    text NOT NULL DEFAULT 'Concept' CHECK (node_label = 'Concept'),
    id            text NOT NULL CHECK (id <> ''),
    scheme_id     text NOT NULL CHECK (scheme_id <> ''),
    slug          text NOT NULL CHECK (slug <> ''),
    pref_label    text NOT NULL CHECK (pref_label <> ''),
    alt_labels    jsonb NOT NULL DEFAULT '[]'::jsonb
                  CHECK (jsonb_typeof(alt_labels) = 'array'),
    definition    text,
    status        text NOT NULL DEFAULT 'live'
                  CHECK (status IN ('live', 'draft', 'superseded')),
    origin        text NOT NULL DEFAULT 'runtime'
                  CHECK (origin IN ('core', 'pack', 'runtime')),
    pack_id       text,
    behavior      jsonb NOT NULL DEFAULT '{}'::jsonb
                  CHECK (jsonb_typeof(behavior) = 'object'),
    embedding     jsonb,
    superseded_by text,
    superseded_at timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    props         jsonb NOT NULL DEFAULT '{}'::jsonb
                  CHECK (jsonb_typeof(props) = 'object'),
    PRIMARY KEY (org_id, graph_id, node_key),
    UNIQUE (org_id, graph_id, scheme_id, slug),
    CONSTRAINT chk_concept_key_matches_id CHECK (id IS NOT NULL AND node_key = id),
    FOREIGN KEY (org_id, graph_id, node_label, node_key)
        REFERENCES public.node_identity (org_id, graph_id, node_label, node_key)
        ON DELETE CASCADE,
    FOREIGN KEY (org_id, graph_id, scheme_id)
        REFERENCES public.concept_scheme (org_id, graph_id, id)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_concept_alt_labels_gin
    ON public.concept USING gin (alt_labels);
CREATE INDEX IF NOT EXISTS idx_concept_pref_label
    ON public.concept (org_id, graph_id, scheme_id, lower(pref_label));
CREATE INDEX IF NOT EXISTS idx_concept_scheme_status
    ON public.concept (org_id, graph_id, scheme_id, status);

-- Attach pgvector generated column + HNSW cosine index when pgvector is
-- available (e.g., pgvector/pgvector:pg16). Guarded rather than issuing
-- `CREATE EXTENSION vector` so PGlite applies and tests this entire migration.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')
       AND to_regprocedure('public.record_embedding_vector(jsonb)') IS NOT NULL
    THEN
        ALTER TABLE public.concept
            ADD COLUMN IF NOT EXISTS embedding_vec vector(384)
            GENERATED ALWAYS AS (public.record_embedding_vector(embedding)) STORED;
        CREATE INDEX IF NOT EXISTS idx_concept_embedding_vec_hnsw
            ON public.concept
            USING hnsw (embedding_vec public.vector_cosine_ops)
            WITH (m = 16, ef_construction = 64)
            WHERE embedding_vec IS NOT NULL;
    END IF;
END $$;

-- ── DAG acyclicity guard for SKOS BROADER relations ────────────────────────
-- Direction: (child)-[:BROADER]->(parent). Adding or updating a BROADER edge
-- from src_key to tgt_key is a cycle iff src_key = tgt_key OR src_key is
-- already reachable above tgt_key via existing BROADER edges.
CREATE OR REPLACE FUNCTION public.prevent_broader_cycle()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    _has_cycle boolean;
BEGIN
    IF NEW.rel_type <> 'BROADER' THEN
        RETURN NEW;
    END IF;
    IF NEW.src_label = NEW.tgt_label AND NEW.src_key = NEW.tgt_key THEN
        RAISE EXCEPTION 'SKOS BROADER self-loop refused (% -> %)',
            NEW.src_key, NEW.tgt_key
            USING ERRCODE = 'check_violation';
    END IF;

    WITH RECURSIVE ancestors AS (
        SELECT r.tgt_label AS lbl, r.tgt_key AS k
        FROM public.relation r
        WHERE r.org_id = NEW.org_id
          AND r.graph_id = NEW.graph_id
          AND r.rel_type = 'BROADER'
          AND r.src_label = NEW.tgt_label
          AND r.src_key = NEW.tgt_key
        UNION
        SELECT r.tgt_label AS lbl, r.tgt_key AS k
        FROM public.relation r
        JOIN ancestors a
          ON r.src_label = a.lbl AND r.src_key = a.k
        WHERE r.org_id = NEW.org_id
          AND r.graph_id = NEW.graph_id
          AND r.rel_type = 'BROADER'
    )
    SELECT EXISTS (
        SELECT 1 FROM ancestors
        WHERE lbl = NEW.src_label AND k = NEW.src_key
    ) INTO _has_cycle;

    IF _has_cycle THEN
        RAISE EXCEPTION 'SKOS BROADER cycle refused (% -> %)',
            NEW.src_key, NEW.tgt_key
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_relation_prevent_broader_cycle ON public.relation;
CREATE TRIGGER trg_relation_prevent_broader_cycle
    BEFORE INSERT OR UPDATE ON public.relation
    FOR EACH ROW
    WHEN (NEW.rel_type = 'BROADER')
    EXECUTE FUNCTION public.prevent_broader_cycle();

-- ── Tenant-isolated RLS & grants ───────────────────────────────────────────
ALTER TABLE public.concept_scheme ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.concept_scheme FORCE ROW LEVEL SECURITY;
ALTER TABLE public.concept ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.concept FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS concept_scheme_read_org ON public.concept_scheme;
CREATE POLICY concept_scheme_read_org ON public.concept_scheme
    FOR SELECT TO authenticated
    USING (org_id = current_setting('app.current_org_id', true));

DROP POLICY IF EXISTS concept_scheme_service_role_all ON public.concept_scheme;
CREATE POLICY concept_scheme_service_role_all ON public.concept_scheme
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

DROP POLICY IF EXISTS concept_read_org ON public.concept;
CREATE POLICY concept_read_org ON public.concept
    FOR SELECT TO authenticated
    USING (org_id = current_setting('app.current_org_id', true));

DROP POLICY IF EXISTS concept_service_role_all ON public.concept;
CREATE POLICY concept_service_role_all ON public.concept
    FOR ALL TO service_role
    USING (true) WITH CHECK (true);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'tortoise_record_app') THEN
        RAISE EXCEPTION 'tortoise_record_app does not exist — apply '
            '20261025000001_record_tenancy_role_and_guc.sql before this file';
    END IF;

    DROP POLICY IF EXISTS concept_scheme_app_tenant ON public.concept_scheme;
    CREATE POLICY concept_scheme_app_tenant ON public.concept_scheme
        FOR ALL TO tortoise_record_app
        USING (org_id = current_setting('app.current_org_id', true))
        WITH CHECK (org_id = current_setting('app.current_org_id', true));

    DROP POLICY IF EXISTS concept_app_tenant ON public.concept;
    CREATE POLICY concept_app_tenant ON public.concept
        FOR ALL TO tortoise_record_app
        USING (org_id = current_setting('app.current_org_id', true))
        WITH CHECK (org_id = current_setting('app.current_org_id', true));

    EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON public.concept_scheme TO tortoise_record_app';
    EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON public.concept TO tortoise_record_app';
END $$;

REVOKE ALL ON public.concept_scheme FROM anon, authenticated, public;
GRANT SELECT ON public.concept_scheme TO authenticated;

REVOKE ALL ON public.concept FROM anon, authenticated, public;
GRANT SELECT ON public.concept TO authenticated;
