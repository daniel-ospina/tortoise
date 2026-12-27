-- ============================================================================
-- Migration 20261228000000: Permission Management v2 — tables, policy epoch,
-- and Space-ID pre-filtering on lexical retrieval RPCs (Perm-W2, #17582)
-- ----------------------------------------------------------------------------
-- Additive and reversible. Everything below is `IF NOT EXISTS` or a
-- `CREATE OR REPLACE`; the rollback block at the foot drops only the new
-- objects (never the pre-existing permission tables from 20261223000000).
--
-- 1. New permission-v2 tables (RLS-enabled, service_role only):
--    org_groups, org_group_members, org_agents, org_agent_grants,
--    org_space_grants.
-- 2. `policy_epoch` counters on org_permission_settings and graphs plus
--    `public.increment_policy_epoch(...)`.
-- 3. `public.record_item_allowed_by_space(...)` — the SECURITY DEFINER helper
--    used by lexical and vector record retrieval to pre-filter by Space ID
--    INSIDE SQL BEFORE any LIMIT, so hidden spaces never starve a result page
--    and never inflate read latency with a tenant-sized item-ID list.
-- 4. All five lexical search RPCs gain an optional trailing
--    `p_allowed_space_ids text[] DEFAULT NULL` parameter (the old signatures
--    are dropped first so the defaulted overload is unambiguous).
--
-- The pre-existing five #16614 security invariants are preserved on every
-- replaced function: SECURITY DEFINER, STABLE, search_path pinned,
-- force_custom_plan, tenant read strictly from app.current_org_id, and
-- EXECUTE granted only to tortoise_record_app.
-- ============================================================================
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15s';

-- ── 1. Permission v2 tables ─────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.org_groups (
    id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, name)
);

CREATE TABLE IF NOT EXISTS public.org_group_members (
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    group_id text NOT NULL REFERENCES public.org_groups(id) ON DELETE CASCADE,
    user_id text NOT NULL,
    added_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, group_id, user_id)
);
CREATE INDEX IF NOT EXISTS org_group_members_user_idx
    ON public.org_group_members (org_id, user_id);

CREATE TABLE IF NOT EXISTS public.org_agents (
    id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    owner_user_id text,
    name text NOT NULL,
    harness text NOT NULL DEFAULT '',
    oauth_client_id text,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled', 'revoked')),
    policy_epoch bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS org_agents_org_idx
    ON public.org_agents (org_id, status);

CREATE TABLE IF NOT EXISTS public.org_agent_grants (
    grant_id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    agent_id text NOT NULL REFERENCES public.org_agents(id) ON DELETE CASCADE,
    graph_id text NOT NULL DEFAULT 'default',
    scope_id text,
    can_read boolean NOT NULL DEFAULT false,
    can_write boolean NOT NULL DEFAULT false,
    can_delete boolean NOT NULL DEFAULT true,
    can_share_internal boolean NOT NULL DEFAULT false,
    can_share_external boolean NOT NULL DEFAULT false,
    allow_raw_sources boolean NOT NULL DEFAULT false,
    expires_at timestamptz,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
    granted_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS org_agent_grants_agent_idx
    ON public.org_agent_grants (org_id, agent_id, status);

CREATE TABLE IF NOT EXISTS public.org_space_grants (
    grant_id text PRIMARY KEY,
    org_id text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    principal_id text NOT NULL,
    principal_type text NOT NULL CHECK (principal_type IN ('user', 'group', 'api_key', 'agent')),
    graph_id text NOT NULL DEFAULT 'default',
    scope_id text NOT NULL,
    can_read boolean NOT NULL DEFAULT true,
    can_write boolean NOT NULL DEFAULT false,
    can_delete boolean NOT NULL DEFAULT true,
    can_share_internal boolean NOT NULL DEFAULT true,
    can_share_external boolean NOT NULL DEFAULT false,
    allow_raw_sources boolean NOT NULL DEFAULT false,
    grant_kind text NOT NULL DEFAULT 'preset' CHECK (grant_kind IN ('owner', 'steward', 'preset', 'jit')),
    expires_at timestamptz,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
    granted_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    FOREIGN KEY (org_id, scope_id) REFERENCES public.org_permission_spaces(org_id, scope_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS org_space_grants_principal_idx
    ON public.org_space_grants (org_id, principal_id, status);
CREATE INDEX IF NOT EXISTS org_space_grants_scope_idx
    ON public.org_space_grants (org_id, scope_id, status);

ALTER TABLE public.org_groups ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_groups FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_groups TO service_role;
DROP POLICY IF EXISTS org_groups_service_role_all ON public.org_groups;
CREATE POLICY org_groups_service_role_all ON public.org_groups
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_group_members ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_group_members FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_group_members TO service_role;
DROP POLICY IF EXISTS org_group_members_service_role_all ON public.org_group_members;
CREATE POLICY org_group_members_service_role_all ON public.org_group_members
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_agents ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_agents FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_agents TO service_role;
DROP POLICY IF EXISTS org_agents_service_role_all ON public.org_agents;
CREATE POLICY org_agents_service_role_all ON public.org_agents
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_agent_grants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_agent_grants FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_agent_grants TO service_role;
DROP POLICY IF EXISTS org_agent_grants_service_role_all ON public.org_agent_grants;
CREATE POLICY org_agent_grants_service_role_all ON public.org_agent_grants
    FOR ALL TO service_role USING (true) WITH CHECK (true);

ALTER TABLE public.org_space_grants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_space_grants FROM PUBLIC, anon, authenticated;
GRANT ALL ON public.org_space_grants TO service_role;
DROP POLICY IF EXISTS org_space_grants_service_role_all ON public.org_space_grants;
CREATE POLICY org_space_grants_service_role_all ON public.org_space_grants
    FOR ALL TO service_role USING (true) WITH CHECK (true);

-- ── 2. policy_epoch counters ────────────────────────────────────────────────

ALTER TABLE public.org_permission_settings
    ADD COLUMN IF NOT EXISTS policy_epoch bigint NOT NULL DEFAULT 1;
ALTER TABLE public.graphs
    ADD COLUMN IF NOT EXISTS policy_epoch bigint NOT NULL DEFAULT 1;

CREATE OR REPLACE FUNCTION public.increment_policy_epoch(
    p_org_id text,
    p_graph_id text DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_epoch bigint;
BEGIN
    IF p_org_id IS NULL OR p_org_id = '' THEN
        RAISE EXCEPTION 'increment_policy_epoch: p_org_id is required';
    END IF;
    INSERT INTO public.org_permission_settings (org_id, policy_epoch)
    VALUES (p_org_id, 2)
    ON CONFLICT (org_id) DO UPDATE
        SET policy_epoch = org_permission_settings.policy_epoch + 1
    RETURNING policy_epoch INTO v_epoch;
    IF p_graph_id IS NOT NULL AND p_graph_id <> '' THEN
        UPDATE public.graphs
           SET policy_epoch = policy_epoch + 1
         WHERE org_id = p_org_id AND id = p_graph_id;
    END IF;
    RETURN v_epoch;
END;
$$;

REVOKE ALL ON FUNCTION public.increment_policy_epoch(text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.increment_policy_epoch(text, text)
    TO service_role;

-- ── 3. Space pre-filter predicate helper ────────────────────────────────────

CREATE OR REPLACE FUNCTION public.record_item_allowed_by_space(
    p_org_id text,
    p_item_id text,
    p_allowed_space_ids text[],
    p_graph_namespace text DEFAULT NULL
) RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT p_allowed_space_ids IS NULL
        OR EXISTS (
            SELECT 1
              FROM public.org_item_scopes AS s
             WHERE s.org_id = p_org_id
               AND s.item_id = p_item_id
               AND s.scope_id = ANY (p_allowed_space_ids)
               AND (p_graph_namespace IS NULL OR s.graph_namespace = p_graph_namespace)
        );
$$;

REVOKE ALL ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
    TO service_role;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'tortoise_record_app') THEN
        GRANT EXECUTE ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
            TO tortoise_record_app;
    END IF;
END $$;

-- ── 4. Lexical retrieval RPCs with optional Space-ID pre-filter ─────────────

DROP FUNCTION IF EXISTS public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[]);
CREATE OR REPLACE FUNCTION public.record_lexical_search_point(
    p_graph_id             text,
    p_query                text,
    p_terms                text[],
    p_limit                integer,
    p_excluded_statuses    text[]  DEFAULT NULL,
    p_exclude_outdated     boolean DEFAULT true,
    p_exclude_terminal_pos boolean DEFAULT true,
    p_kinds                text[]  DEFAULT NULL,
    p_kind_concept_ids     text[]  DEFAULT NULL,
    p_allowed_space_ids text[] DEFAULT NULL,
    p_graph_namespace text DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id     text;
    v_exact_q    tsquery;
    v_or_q       tsquery;
    v_pair_q     tsquery;
    v_term       text;
    v_term_q     tsquery;
    v_valid_qs   tsquery[] := ARRAY[]::tsquery[];
    v_n_valid    integer   := 0;
    v_cap        integer   := 0;
    v_exact_cap  integer   := 300;
    v_i          integer;
    v_j          integer;
    v_pair_term  tsquery;
    v_rows       integer   := 0;
    v_seen_keys  text[]    := ARRAY[]::text[];
    v_rec        record;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_point: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_point: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_term_q IS NOT NULL AND pg_catalog.numnode(v_term_q) > 0 THEN
                v_valid_qs := pg_catalog.array_append(v_valid_qs, v_term_q);
                IF v_or_q IS NULL THEN
                    v_or_q := v_term_q;
                ELSE
                    v_or_q := v_or_q || v_term_q;
                END IF;
            END IF;
        END LOOP;
        v_n_valid := coalesce(pg_catalog.array_length(v_valid_qs, 1), 0);
        IF v_n_valid >= 2 THEN
            v_cap := LEAST(v_n_valid, 6);
            FOR v_i IN 1 .. v_cap - 1 LOOP
                FOR v_j IN v_i + 1 .. v_cap LOOP
                    v_pair_term := v_valid_qs[v_i] && v_valid_qs[v_j];
                    IF v_pair_q IS NULL THEN
                        v_pair_q := v_pair_term;
                    ELSE
                        v_pair_q := v_pair_q || v_pair_term;
                    END IF;
                END LOOP;
            END LOOP;
        END IF;
    ELSE
        v_or_q := NULL;
        v_pair_q := NULL;
    END IF;

    -- Phase 1A: Bounded exact all-term AND match first (300 for single-term
    -- common words like 'tortoise' (#17402), 500 for multi-term exact AND).
    IF v_exact_q IS NOT NULL AND pg_catalog.numnode(v_exact_q) > 0 THEN
        v_exact_cap := CASE
            WHEN pg_catalog.numnode(v_exact_q) <= 1 THEN GREATEST(p_limit, 300)
            ELSE GREATEST(p_limit, 500)
        END;
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.id,
                    t.search_tsv,
                    t.content,
                    t.search_keys,
                    t.quote,
                    t.props,
                    t.updated_at,
                    t.created_at
                FROM public.point AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                          || ' ' || coalesce(t.quote, '')
                          || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_exact_q
                  AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
                  AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
                  AND (
                      NOT coalesce(p_exclude_terminal_pos, false)
                      OR NOT (
                          coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                          OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
                      )
                  )
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                LIMIT v_exact_cap
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                CASE
                    WHEN v_or_q IS NOT NULL THEN
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                        + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                    ELSE
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                END AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT coalesce(
                    t.search_tsv,
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', ''))
                ) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT p_limit
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit THEN
        RETURN;
    END IF;

    -- Phase 1B: Bounded pairwise-AND candidates (capped at 300 before scoring).
    IF v_pair_q IS NOT NULL THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.id,
                    t.search_tsv,
                    t.content,
                    t.search_keys,
                    t.quote,
                    t.props,
                    t.updated_at,
                    t.created_at
                FROM public.point AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                          || ' ' || coalesce(t.quote, '')
                          || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_pair_q
                  AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
                  AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
                  AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
                  AND (
                      NOT coalesce(p_exclude_terminal_pos, false)
                      OR NOT (
                          coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                          OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
                      )
                  )
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                LIMIT GREATEST(p_limit, 300)
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                (
                    pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                    + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                ) AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT coalesce(
                    t.search_tsv,
                    to_tsvector('simple',
                        coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                        || ' ' || coalesce(t.quote, '')
                        || ' ' || coalesce(t.props->>'_aliasText', ''))
                ) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT (p_limit - v_rows)
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit OR v_or_q IS NULL THEN
        RETURN;
    END IF;

    -- Phase 2: Bounded single-term OR backfill (capped at 300 before scoring).
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.id,
            t.search_tsv,
            t.content,
            t.search_keys,
            t.quote,
            t.props,
            t.updated_at,
            t.created_at
        FROM public.point AS t
        WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                  || ' ' || coalesce(t.quote, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_or_q
          AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
          AND (p_excluded_statuses IS NULL OR coalesce(t.status, '') <> ALL(p_excluded_statuses))
          AND (NOT coalesce(p_exclude_outdated, false) OR coalesce(t.outdated, false) IS NOT TRUE)
          AND (
              NOT coalesce(p_exclude_terminal_pos, false)
              OR NOT (
                  coalesce(nullif(t.props -> 'isClosed', 'null'::jsonb), 'false'::jsonb) <> 'false'::jsonb
                  OR coalesce(t.props ->> 'pipelineSlot', '') = 'terminal'
              )
          )
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.point_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
        LIMIT GREATEST(p_limit, 300)
    )
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        (
            pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
            + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
        ) AS hit_score
    FROM cand AS t
    CROSS JOIN LATERAL (
        SELECT coalesce(
            t.search_tsv,
            to_tsvector('simple',
                coalesce(t.content, '') || ' ' || coalesce(t.search_keys, '')
                || ' ' || coalesce(t.quote, '')
                || ' ' || coalesce(t.props->>'_aliasText', ''))
        ) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT (p_limit - v_rows);
END $$;
REVOKE ALL ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[], text[], text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[], text[], text) TO tortoise_record_app;

DROP FUNCTION IF EXISTS public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[]);
CREATE OR REPLACE FUNCTION public.record_lexical_search_object(
    p_graph_id                  text,
    p_query                     text,
    p_terms                     text[],
    p_limit                     integer,
    p_excluded_keys             text[] DEFAULT NULL,
    p_kinds                     text[] DEFAULT NULL,
    p_kind_concept_ids          text[] DEFAULT NULL,
    p_excluded_kinds            text[] DEFAULT NULL,
    p_excluded_kind_concept_ids text[] DEFAULT NULL,
    p_allowed_space_ids text[] DEFAULT NULL,
    p_graph_namespace text DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id     text;
    v_exact_q    tsquery;
    v_or_q       tsquery;
    v_pair_q     tsquery;
    v_term       text;
    v_term_q     tsquery;
    v_valid_qs   tsquery[] := ARRAY[]::tsquery[];
    v_n_valid    integer   := 0;
    v_cap        integer   := 0;
    v_i          integer;
    v_j          integer;
    v_pair_term  tsquery;
    v_rows       integer   := 0;
    v_seen_keys  text[]    := ARRAY[]::text[];
    v_rec        record;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_object: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_object: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_term_q IS NOT NULL AND pg_catalog.numnode(v_term_q) > 0 THEN
                v_valid_qs := pg_catalog.array_append(v_valid_qs, v_term_q);
                IF v_or_q IS NULL THEN
                    v_or_q := v_term_q;
                ELSE
                    v_or_q := v_or_q || v_term_q;
                END IF;
            END IF;
        END LOOP;
        v_n_valid := coalesce(pg_catalog.array_length(v_valid_qs, 1), 0);
        IF v_n_valid >= 2 THEN
            v_cap := LEAST(v_n_valid, 6);
            FOR v_i IN 1 .. v_cap - 1 LOOP
                FOR v_j IN v_i + 1 .. v_cap LOOP
                    v_pair_term := v_valid_qs[v_i] && v_valid_qs[v_j];
                    IF v_pair_q IS NULL THEN
                        v_pair_q := v_pair_term;
                    ELSE
                        v_pair_q := v_pair_q || v_pair_term;
                    END IF;
                END LOOP;
            END LOOP;
        END IF;
    ELSE
        v_or_q := NULL;
        v_pair_q := NULL;
    END IF;

    -- Phase 1A: Bounded exact all-term AND match first
    IF v_exact_q IS NOT NULL AND pg_catalog.numnode(v_exact_q) > 0 THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.id,
                    t.name,
                    t.title,
                    t.canonical_name,
                    t.props,
                    t.created_at
                FROM public.object AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                          || ' ' || coalesce(t.canonical_name, '')
                          || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_exact_q
                  AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND coalesce(t.object_kind, 'other') = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                  AND (p_excluded_kinds IS NULL OR coalesce(t.object_kind, 'other') <> ALL(p_excluded_kinds))
                  AND (
                      p_excluded_kind_concept_ids IS NULL
                      OR t.kind_concept_id IS NULL
                      OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
                  )
                LIMIT GREATEST(p_limit, 300)
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                CASE
                    WHEN v_or_q IS NOT NULL THEN
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                        + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                    ELSE
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                END AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT to_tsvector('simple',
                    coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                    || ' ' || coalesce(t.canonical_name, '')
                    || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                coalesce(t.created_at, '') DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT p_limit
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit THEN
        RETURN;
    END IF;

    -- Phase 1B: Bounded pairwise-AND candidates (capped at 300)
    IF v_pair_q IS NOT NULL THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.id,
                    t.name,
                    t.title,
                    t.canonical_name,
                    t.props,
                    t.created_at
                FROM public.object AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                          || ' ' || coalesce(t.canonical_name, '')
                          || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_pair_q
                  AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
                  AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND coalesce(t.object_kind, 'other') = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                  AND (p_excluded_kinds IS NULL OR coalesce(t.object_kind, 'other') <> ALL(p_excluded_kinds))
                  AND (
                      p_excluded_kind_concept_ids IS NULL
                      OR t.kind_concept_id IS NULL
                      OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
                  )
                LIMIT GREATEST(p_limit, 300)
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.id, t.node_key) AS r_hit_key,
                (
                    pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                    + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                ) AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT to_tsvector('simple',
                    coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                    || ' ' || coalesce(t.canonical_name, '')
                    || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                coalesce(t.created_at, '') DESC,
                coalesce(coalesce(t.id, t.node_key), '') DESC
            LIMIT (p_limit - v_rows)
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit OR v_or_q IS NULL THEN
        RETURN;
    END IF;

    -- Phase 2: Bounded single-term OR backfill (capped at 300)
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.id,
            t.name,
            t.title,
            t.canonical_name,
            t.props,
            t.created_at
        FROM public.object AS t
        WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.name, '') || ' ' || coalesce(t.title, '')
                  || ' ' || coalesce(t.canonical_name, '')
                  || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_or_q
          AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
          AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND coalesce(t.object_kind, 'other') = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
          AND (p_excluded_kinds IS NULL OR coalesce(t.object_kind, 'other') <> ALL(p_excluded_kinds))
          AND (
              p_excluded_kind_concept_ids IS NULL
              OR t.kind_concept_id IS NULL
              OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
          )
        LIMIT GREATEST(p_limit, 300)
    )
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        (
            pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
            + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
        ) AS hit_score
    FROM cand AS t
    CROSS JOIN LATERAL (
        SELECT to_tsvector('simple',
            coalesce(t.name, '') || ' ' || coalesce(t.title, '')
            || ' ' || coalesce(t.canonical_name, '')
            || ' ' || coalesce(t.props->>'_aliasText', '')) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        coalesce(t.created_at, '') DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT (p_limit - v_rows);
END $$;
REVOKE ALL ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text) TO tortoise_record_app;

DROP FUNCTION IF EXISTS public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[]);
CREATE OR REPLACE FUNCTION public.record_lexical_search_event(
    p_graph_id         text,
    p_query            text,
    p_terms            text[],
    p_limit            integer,
    p_excluded_keys    text[] DEFAULT NULL,
    p_kinds            text[] DEFAULT NULL,
    p_kind_concept_ids text[] DEFAULT NULL,
    p_allowed_space_ids text[] DEFAULT NULL,
    p_graph_namespace text DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id     text;
    v_exact_q    tsquery;
    v_or_q       tsquery;
    v_pair_q     tsquery;
    v_term       text;
    v_term_q     tsquery;
    v_valid_qs   tsquery[] := ARRAY[]::tsquery[];
    v_n_valid    integer   := 0;
    v_cap        integer   := 0;
    v_i          integer;
    v_j          integer;
    v_pair_term  tsquery;
    v_rows       integer   := 0;
    v_seen_keys  text[]    := ARRAY[]::text[];
    v_rec        record;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_event: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_event: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_term_q IS NOT NULL AND pg_catalog.numnode(v_term_q) > 0 THEN
                v_valid_qs := pg_catalog.array_append(v_valid_qs, v_term_q);
                IF v_or_q IS NULL THEN
                    v_or_q := v_term_q;
                ELSE
                    v_or_q := v_or_q || v_term_q;
                END IF;
            END IF;
        END LOOP;
        v_n_valid := coalesce(pg_catalog.array_length(v_valid_qs, 1), 0);
        IF v_n_valid >= 2 THEN
            v_cap := LEAST(v_n_valid, 6);
            FOR v_i IN 1 .. v_cap - 1 LOOP
                FOR v_j IN v_i + 1 .. v_cap LOOP
                    v_pair_term := v_valid_qs[v_i] && v_valid_qs[v_j];
                    IF v_pair_q IS NULL THEN
                        v_pair_q := v_pair_term;
                    ELSE
                        v_pair_q := v_pair_q || v_pair_term;
                    END IF;
                END LOOP;
            END LOOP;
        END IF;
    ELSE
        v_or_q := NULL;
        v_pair_q := NULL;
    END IF;

    -- Phase 1A: Bounded exact all-term AND match first
    IF v_exact_q IS NOT NULL AND pg_catalog.numnode(v_exact_q) > 0 THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.event_id,
                    t.subject,
                    t.name,
                    t.updated_at,
                    t.captured_at
                FROM public.event AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) @@ v_exact_q
                  AND (p_excluded_keys IS NULL OR coalesce(t.event_id, t.node_key) <> ALL(p_excluded_keys))
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND t.event_kind = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                LIMIT GREATEST(p_limit, 300)
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.event_id, t.node_key) AS r_hit_key,
                CASE
                    WHEN v_or_q IS NOT NULL THEN
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                        + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                    ELSE
                        pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                END AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT to_tsvector('simple',
                    coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.captured_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.event_id, t.node_key), '') DESC,
                t.node_key
            LIMIT p_limit
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit THEN
        RETURN;
    END IF;

    -- Phase 1B: Bounded pairwise-AND candidates (capped at 300)
    IF v_pair_q IS NOT NULL THEN
        FOR v_rec IN
            WITH cand AS MATERIALIZED (
                SELECT
                    t.node_key,
                    t.event_id,
                    t.subject,
                    t.name,
                    t.updated_at,
                    t.captured_at
                FROM public.event AS t
                WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
                  AND t.graph_id = p_graph_id
                  AND to_tsvector('simple',
                          coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) @@ v_pair_q
                  AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
                  AND (p_excluded_keys IS NULL OR coalesce(t.event_id, t.node_key) <> ALL(p_excluded_keys))
                  AND (
                      (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
                      OR (p_kinds IS NOT NULL AND t.event_kind = ANY(p_kinds))
                      OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
                  )
                LIMIT GREATEST(p_limit, 300)
            )
            SELECT
                t.node_key AS r_node_key,
                coalesce(t.event_id, t.node_key) AS r_hit_key,
                (
                    pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
                    + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
                ) AS r_score
            FROM cand AS t
            CROSS JOIN LATERAL (
                SELECT to_tsvector('simple',
                    coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) AS tsv
            ) AS v
            ORDER BY
                3 DESC,
                CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.captured_at, '') ELSE t.updated_at END DESC,
                coalesce(coalesce(t.event_id, t.node_key), '') DESC,
                t.node_key
            LIMIT (p_limit - v_rows)
        LOOP
            v_rows := v_rows + 1;
            v_seen_keys := pg_catalog.array_append(v_seen_keys, v_rec.r_node_key);
            node_key := v_rec.r_node_key;
            hit_key := v_rec.r_hit_key;
            score := v_rec.r_score;
            RETURN NEXT;
        END LOOP;
    END IF;

    IF v_rows >= p_limit OR v_or_q IS NULL THEN
        RETURN;
    END IF;

    -- Phase 2: Bounded single-term OR backfill (capped at 300)
    RETURN QUERY
    WITH cand AS MATERIALIZED (
        SELECT
            t.node_key,
            t.event_id,
            t.subject,
            t.name,
            t.updated_at,
            t.captured_at
        FROM public.event AS t
        WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
          AND t.graph_id = p_graph_id
          AND to_tsvector('simple',
                  coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) @@ v_or_q
          AND (v_rows = 0 OR NOT (t.node_key = ANY(v_seen_keys)))
          AND (p_excluded_keys IS NULL OR coalesce(t.event_id, t.node_key) <> ALL(p_excluded_keys))
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.event_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
        LIMIT GREATEST(p_limit, 300)
    )
    SELECT
        t.node_key,
        coalesce(t.event_id, t.node_key) AS hit_key,
        (
            pg_catalog.ts_rank_cd(v.tsv, v_exact_q)::double precision
            + pg_catalog.ts_rank_cd(v.tsv, v_or_q)::double precision * 0.001::double precision
        ) AS hit_score
    FROM cand AS t
    CROSS JOIN LATERAL (
        SELECT to_tsvector('simple',
            coalesce(t.subject, '') || ' ' || coalesce(t.name, '')) AS tsv
    ) AS v
    ORDER BY
        3 DESC,
        CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.captured_at, '') ELSE t.updated_at END DESC,
        coalesce(coalesce(t.event_id, t.node_key), '') DESC,
        t.node_key
    LIMIT (p_limit - v_rows);
END $$;
REVOKE ALL ON FUNCTION public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[], text[], text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[], text[], text) TO tortoise_record_app;

DROP FUNCTION IF EXISTS public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[]);
CREATE OR REPLACE FUNCTION public.record_lexical_search_subject(
    p_graph_id                  text,
    p_query                     text,
    p_terms                     text[],
    p_limit                     integer,
    p_excluded_keys             text[] DEFAULT NULL,
    p_kinds                     text[] DEFAULT NULL,
    p_kind_concept_ids          text[] DEFAULT NULL,
    p_excluded_kinds            text[] DEFAULT NULL,
    p_excluded_kind_concept_ids text[] DEFAULT NULL,
    p_allowed_space_ids text[] DEFAULT NULL,
    p_graph_namespace text DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_subject: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_subject: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    RETURN QUERY
    SELECT
        t.node_key,
        coalesce(t.id, t.node_key) AS hit_key,
        CASE
            WHEN v_or_q IS NOT NULL THEN
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
                + pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_or_q
                )::double precision * 0.001::double precision
            ELSE
                pg_catalog.ts_rank_cd(
                    to_tsvector('simple',
                        coalesce(t.name, '')
                        || ' ' || coalesce(t.props->>'_aliasText', '')),
                    v_exact_q
                )::double precision
        END AS hit_score
    FROM public.subject AS t
    WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
      AND t.graph_id = p_graph_id
      AND to_tsvector('simple',
              coalesce(t.name, '')
              || ' ' || coalesce(t.props->>'_aliasText', '')) @@ v_match_q
      AND (p_excluded_keys IS NULL OR coalesce(t.id, t.node_key) <> ALL(p_excluded_keys))
      AND (
          (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
          OR (p_kinds IS NOT NULL AND coalesce(t.subject_kind, 'other') = ANY(p_kinds))
          OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
      )
      AND (p_excluded_kinds IS NULL OR coalesce(t.subject_kind, 'other') <> ALL(p_excluded_kinds))
      AND (
          p_excluded_kind_concept_ids IS NULL
          OR t.kind_concept_id IS NULL
          OR t.kind_concept_id <> ALL(p_excluded_kind_concept_ids)
      )
    ORDER BY
        3 DESC,
        coalesce(t.created_at, '') DESC,
        coalesce(coalesce(t.id, t.node_key), '') DESC
    LIMIT p_limit;
END $$;
REVOKE ALL ON FUNCTION public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text) TO tortoise_record_app;

DROP FUNCTION IF EXISTS public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[]);
CREATE OR REPLACE FUNCTION public.record_lexical_search_source(
    p_graph_id         text,
    p_query            text,
    p_terms            text[],
    p_limit            integer,
    p_is_document      boolean DEFAULT false,
    p_kinds            text[]  DEFAULT NULL,
    p_kind_concept_ids text[]  DEFAULT NULL,
    p_allowed_space_ids text[] DEFAULT NULL,
    p_graph_namespace text DEFAULT NULL
)
RETURNS TABLE(node_key text, hit_key text, score double precision)
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_org_id  text;
    v_exact_q tsquery;
    v_or_q    tsquery;
    v_match_q tsquery;
    v_term    text;
    v_term_q  tsquery;
BEGIN
    v_org_id := NULLIF(pg_catalog.current_setting('app.current_org_id', true), '');
    IF v_org_id IS NULL THEN
        RAISE EXCEPTION 'record_lexical_search_source: app.current_org_id is required'
            USING ERRCODE = '42501';
    END IF;
    IF p_graph_id IS NULL OR p_graph_id = '' THEN
        RAISE EXCEPTION 'record_lexical_search_source: p_graph_id is required';
    END IF;
    IF p_query IS NULL OR pg_catalog.btrim(p_query) = '' OR p_limit IS NULL OR p_limit <= 0 THEN
        RETURN;
    END IF;

    v_exact_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, p_query);
    IF p_terms IS NOT NULL AND pg_catalog.array_length(p_terms, 1) > 1 THEN
        FOREACH v_term IN ARRAY p_terms LOOP
            v_term_q := pg_catalog.plainto_tsquery('simple'::pg_catalog.regconfig, v_term);
            IF v_or_q IS NULL THEN
                v_or_q := v_term_q;
            ELSE
                v_or_q := v_or_q || v_term_q;
            END IF;
        END LOOP;
        v_match_q := v_exact_q || v_or_q;
    ELSE
        v_or_q := NULL;
        v_match_q := v_exact_q;
    END IF;

    IF coalesce(p_is_document, false) THEN
        RETURN QUERY
        SELECT
            t.node_key,
            coalesce(t.url, t.node_key) AS hit_key,
            CASE
                WHEN v_or_q IS NOT NULL THEN
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
                    + pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_or_q
                    )::double precision * 0.001::double precision
                ELSE
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
            END AS hit_score
        FROM public.source AS t
        WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
          AND t.graph_id = p_graph_id
          AND t.document_kind IS NOT NULL
          AND to_tsvector('simple', coalesce(t._search_text, '')) @@ v_match_q
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.document_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.genre_concept_id = ANY(p_kind_concept_ids))
          )
        ORDER BY
            3 DESC,
            CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
            coalesce(coalesce(t.url, t.node_key), '') DESC,
            t.node_key
        LIMIT p_limit;
    ELSE
        RETURN QUERY
        SELECT
            t.node_key,
            coalesce(t.url, t.node_key) AS hit_key,
            CASE
                WHEN v_or_q IS NOT NULL THEN
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
                    + pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_or_q
                    )::double precision * 0.001::double precision
                ELSE
                    pg_catalog.ts_rank_cd(
                        to_tsvector('simple', coalesce(t._search_text, '')),
                        v_exact_q
                    )::double precision
            END AS hit_score
        FROM public.source AS t
        WHERE t.org_id = v_org_id
          AND (p_allowed_space_ids IS NULL OR EXISTS (
              SELECT 1 FROM public.org_item_scopes AS _ois
              WHERE _ois.org_id = v_org_id
                AND _ois.item_id = coalesce(t.id, t.node_key)
                AND _ois.scope_id = ANY(p_allowed_space_ids)
                AND (p_graph_namespace IS NULL OR _ois.graph_namespace = p_graph_namespace)
          ))
          AND t.graph_id = p_graph_id
          AND t.document_kind IS NULL
          AND to_tsvector('simple', coalesce(t._search_text, '')) @@ v_match_q
          AND (
              (p_kinds IS NULL AND p_kind_concept_ids IS NULL)
              OR (p_kinds IS NOT NULL AND t.source_kind = ANY(p_kinds))
              OR (p_kind_concept_ids IS NOT NULL AND t.kind_concept_id = ANY(p_kind_concept_ids))
          )
        ORDER BY
            3 DESC,
            CASE WHEN coalesce(t.updated_at, '') = '' THEN coalesce(t.created_at, '') ELSE t.updated_at END DESC,
            coalesce(coalesce(t.url, t.node_key), '') DESC,
            t.node_key
        LIMIT p_limit;
    END IF;
END $$;
REVOKE ALL ON FUNCTION public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[], text[], text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[], text[], text) TO tortoise_record_app;

-- ── Rollback (manual) ───────────────────────────────────────────────────────
-- DROP FUNCTION IF EXISTS public.record_lexical_search_point(text, text, text[], integer, text[], boolean, boolean, text[], text[], text[], text);
-- DROP FUNCTION IF EXISTS public.record_lexical_search_object(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text);
-- DROP FUNCTION IF EXISTS public.record_lexical_search_event(text, text, text[], integer, text[], text[], text[], text[], text);
-- DROP FUNCTION IF EXISTS public.record_lexical_search_subject(text, text, text[], integer, text[], text[], text[], text[], text[], text[], text);
-- DROP FUNCTION IF EXISTS public.record_lexical_search_source(text, text, text[], integer, boolean, text[], text[], text[], text);
-- DROP FUNCTION IF EXISTS public.record_item_allowed_by_space(text, text, text[], text);
-- DROP FUNCTION IF EXISTS public.increment_policy_epoch(text, text);
-- ALTER TABLE public.graphs DROP COLUMN IF EXISTS policy_epoch;
-- ALTER TABLE public.org_permission_settings DROP COLUMN IF EXISTS policy_epoch;
-- DROP TABLE IF EXISTS public.org_space_grants;
-- DROP TABLE IF EXISTS public.org_agent_grants;
-- DROP TABLE IF EXISTS public.org_agents;
-- DROP TABLE IF EXISTS public.org_group_members;
-- DROP TABLE IF EXISTS public.org_groups;
