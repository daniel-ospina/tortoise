-- #17582: Install the Space-prefiltered lexical RPCs on the Record migration
-- path. Preserve the ranking, bounded search phases and GIN expressions from
-- the permission migration. The scope table lives in the permission schema.

CREATE OR REPLACE FUNCTION public.record_item_allowed_by_space(
    p_org_id text,
    p_item_id text,
    p_allowed_space_ids text[],
    p_graph_namespace text DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    IF p_allowed_space_ids IS NULL THEN
        RETURN true;
    END IF;
    IF pg_catalog.to_regclass('public.org_item_scopes') IS NULL THEN
        RETURN false;
    END IF;

    -- PL/pgSQL plans this query only after the relation check succeeds.
    RETURN EXISTS (
        SELECT 1
        FROM public.org_item_scopes AS s
        WHERE s.org_id = p_org_id
          AND s.item_id = p_item_id
          AND s.scope_id = ANY(p_allowed_space_ids)
          AND (p_graph_namespace IS NULL OR s.graph_namespace = p_graph_namespace)
    );
END;
$$;

REVOKE ALL ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
    TO tortoise_record_app;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'service_role') THEN
        GRANT EXECUTE ON FUNCTION public.record_item_allowed_by_space(text, text, text[], text)
            TO service_role;
    END IF;
END;
$$;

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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
          AND (p_allowed_space_ids IS NULL OR public.record_item_allowed_by_space(
              v_org_id, coalesce(t.id, t.node_key), p_allowed_space_ids, p_graph_namespace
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
