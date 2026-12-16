-- Migration 20261216140000: Backfill pre-SKOS public.point.tags into core:topics Concepts and TAGGED relations (#16497)
-- ----------------------------------------------------------------------------
-- Parent epic: #15705 (Unified SKOS ConceptScheme & Concept taxonomy).
-- Production safety (#16191):
--   - Bounded lock_timeout and statement_timeout.
--   - No ALTER TABLE, no UPDATE/DELETE on public.point (Step 3 acquires brief
--     FOR SHARE row locks on backfilled pre-SKOS Points until FK checks finish).
--   - Skips any Point that already carries a TAGGED row in public.relation so
--     post-SKOS Points (whose tags were resolved by the live ConceptResolver)
--     are never polluted with duplicate Concepts or extra TAGGED edges.
--   - No temporary helper functions (pure SQL CTEs / anonymous DO block).
--   - Idempotent ON CONFLICT DO NOTHING on every insert.
--   - Zero orphan node_identity rows when a matching Topic Concept already exists
--     (matched by slug, normalized pref_label, normalized alt_labels, or
--     deterministic node_key — including runtime ULID Concepts or concurrent writers).
--   - Exact Unicode whitespace normalization (all 29 Python str.split() code points)
--     and Python str.lower() parity: PostgreSQL UTF-8 lower() (guarded below against
--     plain C ctype) plus the two Unicode SpecialCasing rules SQL lower() omits —
--     U+0130 -> 'i' + U+0307 and Greek final sigma (Σ -> ς before a non-cased
--     boundary) — so slug and deterministic cpt_ IDs match tortoise/ids.py
--     normalize_tag_name / deterministic_tag_id. Parity depends on the database's
--     UTF-8 lower() implementing Unicode simple case mapping.

SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';

-- Verify the database ctype supports Unicode case folding (reject plain C locale).
DO $$
BEGIN
    IF lower(E'\u00c9') <> E'\u00e9' THEN
        RAISE EXCEPTION '20261216140000_record_skos_topics_backfill requires a UTF-8 ctype for Unicode lower()';
    END IF;
END $$;

-- 1. Ensure the default open `core:topics` ConceptScheme exists for every
--    (org_id, graph_id) holding at least one pre-SKOS Point (no existing TAGGED
--    row) with a valid normalized string tag.
WITH point_tags AS (
    SELECT
        p.org_id,
        p.graph_id,
        regexp_replace(
            lower(replace(
                btrim(regexp_replace(
                    elem #>> '{}',
                    E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                    ' ',
                    'g'
                ), ' '),
                U&'\0130',
                'i' || U&'\0307'
            )),
            '([[:alpha:]])σ(?![[:alpha:]])',
            E'\\1ς',
            'g'
        ) AS norm
    FROM public.point p
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
    ) AS elem
    WHERE p.tags IS NOT NULL
      AND jsonb_typeof(p.tags) = 'array'
      AND jsonb_typeof(elem) = 'string'
      AND NOT EXISTS (
          SELECT 1
          FROM public.relation r_ex
          WHERE r_ex.org_id = p.org_id
            AND r_ex.graph_id = p.graph_id
            AND r_ex.src_label = 'Point'
            AND r_ex.src_key = p.node_key
            AND r_ex.rel_type = 'TAGGED'
      )
)
INSERT INTO public.concept_scheme
    (org_id, graph_id, id, slug, role, governance_mode, title, description)
SELECT DISTINCT
    org_id,
    graph_id,
    'cs_core:topics',
    'core:topics',
    'topic',
    'open',
    'Topics',
    'Default open Topic ConceptScheme for Point and entity tags'
FROM point_tags
WHERE norm <> ''
ON CONFLICT DO NOTHING;

-- 2. Materialize missing node_identity + public.concept rows for distinct
--    normalized tags on pre-SKOS Points in each tenant's `core:topics` scheme.
--    Skips any tag that already matches an existing Concept in `core:topics`
--    by slug, normalized pref_label, normalized alt_labels, or deterministic
--    node_key; cleans up any freshly-inserted identity that lost a slug race.
DO $$
DECLARE
    _inserted jsonb;
BEGIN
    WITH point_tags AS (
        SELECT
            p.org_id,
            p.graph_id,
            btrim(regexp_replace(
                elem #>> '{}',
                E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                ' ',
                'g'
            ), ' ') AS collapsed
        FROM public.point p
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
        ) AS elem
        WHERE p.tags IS NOT NULL
          AND jsonb_typeof(p.tags) = 'array'
          AND jsonb_typeof(elem) = 'string'
          AND NOT EXISTS (
              SELECT 1
              FROM public.relation r_ex
              WHERE r_ex.org_id = p.org_id
                AND r_ex.graph_id = p.graph_id
                AND r_ex.src_label = 'Point'
                AND r_ex.src_key = p.node_key
                AND r_ex.rel_type = 'TAGGED'
          )
    ),
    normalized_tags AS (
        SELECT
            org_id,
            graph_id,
            collapsed,
            regexp_replace(
                lower(replace(collapsed, U&'\0130', 'i' || U&'\0307')),
                '([[:alpha:]])σ(?![[:alpha:]])',
                E'\\1ς',
                'g'
            ) AS norm
        FROM point_tags
    ),
    distinct_tags AS (
        SELECT
            org_id,
            graph_id,
            norm
        FROM normalized_tags
        WHERE collapsed <> ''
          AND norm <> ''
        GROUP BY org_id, graph_id, norm
    ),
    missing_concepts AS (
        SELECT
            t.org_id,
            t.graph_id,
            'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16) AS cid
        FROM distinct_tags t
        JOIN public.concept_scheme cs
          ON cs.org_id = t.org_id
         AND cs.graph_id = t.graph_id
         AND cs.slug = 'core:topics'
        WHERE NOT EXISTS (
            SELECT 1
            FROM public.concept c
            WHERE c.org_id = t.org_id
              AND c.graph_id = t.graph_id
              AND c.scheme_id = cs.id
              AND (
                  c.slug = t.norm
                  OR regexp_replace(
                      lower(replace(
                          btrim(regexp_replace(
                              c.pref_label,
                              E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                              ' ',
                              'g'
                          ), ' '),
                          U&'\0130',
                          'i' || U&'\0307'
                      )),
                      '([[:alpha:]])σ(?![[:alpha:]])',
                      E'\\1ς',
                      'g'
                  ) = t.norm
                  OR EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(c.alt_labels) AS alt
                      WHERE jsonb_typeof(alt) = 'string'
                        AND regexp_replace(
                            lower(replace(
                                btrim(regexp_replace(
                                    alt #>> '{}',
                                    E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                                    ' ',
                                    'g'
                                ), ' '),
                                U&'\0130',
                                'i' || U&'\0307'
                            )),
                            '([[:alpha:]])σ(?![[:alpha:]])',
                            E'\\1ς',
                            'g'
                        ) = t.norm
                  )
              )
        )
          AND NOT EXISTS (
            SELECT 1
            FROM public.concept c2
            WHERE c2.org_id = t.org_id
              AND c2.graph_id = t.graph_id
              AND c2.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        )
    ),
    ins_ni AS (
        INSERT INTO public.node_identity (org_id, graph_id, node_label, node_key)
        SELECT org_id, graph_id, 'Concept', cid
        FROM missing_concepts
        ON CONFLICT (org_id, graph_id, node_label, node_key) DO NOTHING
        RETURNING org_id, graph_id, node_key
    )
    SELECT coalesce(
        jsonb_agg(jsonb_build_object(
            'org_id', org_id,
            'graph_id', graph_id,
            'node_key', node_key
        )),
        '[]'::jsonb
    )
    INTO _inserted
    FROM ins_ni;

    WITH point_tags AS (
        SELECT
            p.org_id,
            p.graph_id,
            btrim(regexp_replace(
                elem #>> '{}',
                E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                ' ',
                'g'
            ), ' ') AS collapsed
        FROM public.point p
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
        ) AS elem
        WHERE p.tags IS NOT NULL
          AND jsonb_typeof(p.tags) = 'array'
          AND jsonb_typeof(elem) = 'string'
          AND NOT EXISTS (
              SELECT 1
              FROM public.relation r_ex
              WHERE r_ex.org_id = p.org_id
                AND r_ex.graph_id = p.graph_id
                AND r_ex.src_label = 'Point'
                AND r_ex.src_key = p.node_key
                AND r_ex.rel_type = 'TAGGED'
          )
    ),
    normalized_tags AS (
        SELECT
            org_id,
            graph_id,
            collapsed,
            regexp_replace(
                lower(replace(collapsed, U&'\0130', 'i' || U&'\0307')),
                '([[:alpha:]])σ(?![[:alpha:]])',
                E'\\1ς',
                'g'
            ) AS norm
        FROM point_tags
    ),
    distinct_tags AS (
        SELECT
            org_id,
            graph_id,
            norm,
            min(collapsed COLLATE "C") AS pref_label
        FROM normalized_tags
        WHERE collapsed <> ''
          AND norm <> ''
        GROUP BY org_id, graph_id, norm
    ),
    missing_concepts AS (
        SELECT
            t.org_id,
            t.graph_id,
            cs.id AS scheme_id,
            t.norm AS slug,
            t.pref_label,
            'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16) AS cid
        FROM distinct_tags t
        JOIN public.concept_scheme cs
          ON cs.org_id = t.org_id
         AND cs.graph_id = t.graph_id
         AND cs.slug = 'core:topics'
        JOIN public.node_identity ni
          ON ni.org_id = t.org_id
         AND ni.graph_id = t.graph_id
         AND ni.node_label = 'Concept'
         AND ni.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        WHERE NOT EXISTS (
            SELECT 1
            FROM public.concept c
            WHERE c.org_id = t.org_id
              AND c.graph_id = t.graph_id
              AND c.scheme_id = cs.id
              AND (
                  c.slug = t.norm
                  OR regexp_replace(
                      lower(replace(
                          btrim(regexp_replace(
                              c.pref_label,
                              E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                              ' ',
                              'g'
                          ), ' '),
                          U&'\0130',
                          'i' || U&'\0307'
                      )),
                      '([[:alpha:]])σ(?![[:alpha:]])',
                      E'\\1ς',
                      'g'
                  ) = t.norm
                  OR EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(c.alt_labels) AS alt
                      WHERE jsonb_typeof(alt) = 'string'
                        AND regexp_replace(
                            lower(replace(
                                btrim(regexp_replace(
                                    alt #>> '{}',
                                    E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                                    ' ',
                                    'g'
                                ), ' '),
                                U&'\0130',
                                'i' || U&'\0307'
                            )),
                            '([[:alpha:]])σ(?![[:alpha:]])',
                            E'\\1ς',
                            'g'
                        ) = t.norm
                  )
              )
        )
          AND NOT EXISTS (
            SELECT 1
            FROM public.concept c2
            WHERE c2.org_id = t.org_id
              AND c2.graph_id = t.graph_id
              AND c2.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || t.norm, 'UTF8')), 'hex'), 16)
        )
    )
    INSERT INTO public.concept (
        org_id,
        graph_id,
        node_key,
        node_label,
        id,
        scheme_id,
        slug,
        pref_label,
        alt_labels,
        status,
        origin,
        behavior,
        props
    )
    SELECT
        org_id,
        graph_id,
        cid,
        'Concept',
        cid,
        scheme_id,
        slug,
        pref_label,
        '[]'::jsonb,
        'live',
        'runtime',
        '{}'::jsonb,
        '{}'::jsonb
    FROM missing_concepts
    ON CONFLICT DO NOTHING;

    IF jsonb_array_length(_inserted) > 0 THEN
        DELETE FROM public.node_identity ni
        USING jsonb_to_recordset(_inserted) AS ins(org_id text, graph_id text, node_key text)
        WHERE ni.org_id = ins.org_id
          AND ni.graph_id = ins.graph_id
          AND ni.node_label = 'Concept'
          AND ni.node_key = ins.node_key
          AND NOT EXISTS (
              SELECT 1
              FROM public.concept c
              WHERE c.org_id = ni.org_id
                AND c.graph_id = ni.graph_id
                AND c.node_key = ni.node_key
          );
    END IF;
END $$;

-- 3. Backfill public.relation ('TAGGED') for pre-SKOS Points (Points with no
--    existing TAGGED row), resolving each tag by slug -> pref_label ->
--    alt_labels -> deterministic ID (ordered live -> draft -> superseded) and
--    following superseded_by chains to a live Concept when available.
--    Re-checks p.tags membership and absence of prior TAGGED rows under
--    FOR SHARE OF p so concurrent updates never materialize stale edges.
WITH RECURSIVE superseded_chain AS (
    SELECT
        c.org_id,
        c.graph_id,
        c.node_key AS start_key,
        c.node_key AS cur_key,
        c.status AS cur_status,
        c.superseded_by AS next_key,
        ARRAY[c.node_key] AS visited,
        0 AS depth
    FROM public.concept c
    WHERE c.status = 'superseded'
      AND c.superseded_by IS NOT NULL
    UNION ALL
    SELECT
        sc.org_id,
        sc.graph_id,
        sc.start_key,
        nxt.node_key AS cur_key,
        nxt.status AS cur_status,
        nxt.superseded_by AS next_key,
        sc.visited || nxt.node_key,
        sc.depth + 1
    FROM superseded_chain sc
    JOIN public.concept nxt
      ON nxt.org_id = sc.org_id
     AND nxt.graph_id = sc.graph_id
     AND nxt.node_key = sc.next_key
    WHERE sc.cur_status = 'superseded'
      AND sc.next_key IS NOT NULL
      AND NOT (nxt.node_key = ANY(sc.visited))
      AND sc.depth < 10
),
live_successor AS (
    SELECT DISTINCT ON (org_id, graph_id, start_key)
        org_id,
        graph_id,
        start_key,
        cur_key AS live_key
    FROM superseded_chain
    WHERE cur_status = 'live'
    ORDER BY org_id, graph_id, start_key, depth ASC
),
point_tags AS (
    SELECT
        p.org_id,
        p.graph_id,
        p.node_key AS point_key,
        regexp_replace(
            lower(replace(
                btrim(regexp_replace(
                    elem #>> '{}',
                    E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                    ' ',
                    'g'
                ), ' '),
                U&'\0130',
                'i' || U&'\0307'
            )),
            '([[:alpha:]])σ(?![[:alpha:]])',
            E'\\1ς',
            'g'
        ) AS norm
    FROM public.point p
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(p.tags) = 'array' THEN p.tags ELSE '[]'::jsonb END
    ) AS elem
    WHERE p.tags IS NOT NULL
      AND jsonb_typeof(p.tags) = 'array'
      AND jsonb_typeof(elem) = 'string'
      AND NOT EXISTS (
          SELECT 1
          FROM public.relation r_ex
          WHERE r_ex.org_id = p.org_id
            AND r_ex.graph_id = p.graph_id
            AND r_ex.src_label = 'Point'
            AND r_ex.src_key = p.node_key
            AND r_ex.rel_type = 'TAGGED'
      )
),
matched_concepts AS (
    SELECT
        pt.org_id,
        pt.graph_id,
        pt.point_key,
        pt.norm,
        best.node_key AS matched_key
    FROM point_tags pt
    JOIN public.concept_scheme cs
      ON cs.org_id = pt.org_id
     AND cs.graph_id = pt.graph_id
     AND cs.slug = 'core:topics'
    CROSS JOIN LATERAL (
        SELECT c.node_key
        FROM public.concept c
        WHERE c.org_id = pt.org_id
          AND c.graph_id = pt.graph_id
          AND c.scheme_id = cs.id
          AND (
              c.slug = pt.norm
              OR regexp_replace(
                  lower(replace(
                      btrim(regexp_replace(
                          c.pref_label,
                          E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                          ' ',
                          'g'
                      ), ' '),
                      U&'\0130',
                      'i' || U&'\0307'
                  )),
                  '([[:alpha:]])σ(?![[:alpha:]])',
                  E'\\1ς',
                  'g'
              ) = pt.norm
              OR EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(c.alt_labels) AS alt
                  WHERE jsonb_typeof(alt) = 'string'
                    AND regexp_replace(
                        lower(replace(
                            btrim(regexp_replace(
                                alt #>> '{}',
                                E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                                ' ',
                                'g'
                            ), ' '),
                            U&'\0130',
                            'i' || U&'\0307'
                        )),
                        '([[:alpha:]])σ(?![[:alpha:]])',
                        E'\\1ς',
                        'g'
                    ) = pt.norm
              )
              OR c.node_key = 'cpt_' || left(encode(sha256(convert_to('core:topics:' || pt.norm, 'UTF8')), 'hex'), 16)
          )
        ORDER BY
            CASE c.status
                WHEN 'live' THEN 0
                WHEN 'draft' THEN 1
                WHEN 'superseded' THEN 2
                ELSE 3
            END ASC,
            CASE
                WHEN c.slug = pt.norm THEN 0
                WHEN regexp_replace(
                    lower(replace(
                        btrim(regexp_replace(
                            c.pref_label,
                            E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                            ' ',
                            'g'
                        ), ' '),
                        U&'\0130',
                        'i' || U&'\0307'
                    )),
                    '([[:alpha:]])σ(?![[:alpha:]])',
                    E'\\1ς',
                    'g'
                ) = pt.norm THEN 1
                WHEN EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(c.alt_labels) AS alt
                    WHERE jsonb_typeof(alt) = 'string'
                      AND regexp_replace(
                          lower(replace(
                              btrim(regexp_replace(
                                  alt #>> '{}',
                                  E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                                  ' ',
                                  'g'
                              ), ' '),
                              U&'\0130',
                              'i' || U&'\0307'
                          )),
                          '([[:alpha:]])σ(?![[:alpha:]])',
                          E'\\1ς',
                          'g'
                      ) = pt.norm
                ) THEN 2
                ELSE 3
            END ASC,
            c.node_key ASC
        LIMIT 1
    ) AS best
    WHERE pt.norm <> ''
),
desired_edges AS (
    SELECT DISTINCT
        mc.org_id,
        mc.graph_id,
        mc.point_key,
        mc.norm,
        COALESCE(ls.live_key, mc.matched_key) AS target_concept_key
    FROM matched_concepts mc
    LEFT JOIN live_successor ls
      ON ls.org_id = mc.org_id
     AND ls.graph_id = mc.graph_id
     AND ls.start_key = mc.matched_key
    WHERE mc.matched_key IS NOT NULL
)
INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT
    p.org_id,
    p.graph_id,
    'TAGGED',
    'Point',
    p.node_key,
    'Concept',
    tgt.node_key,
    0,
    '{}'::jsonb
FROM desired_edges e
JOIN public.point p
  ON p.org_id = e.org_id
 AND p.graph_id = e.graph_id
 AND p.node_key = e.point_key
 AND p.tags IS NOT NULL
 AND jsonb_typeof(p.tags) = 'array'
 AND NOT EXISTS (
     SELECT 1
     FROM public.relation r_ex
     WHERE r_ex.org_id = p.org_id
       AND r_ex.graph_id = p.graph_id
       AND r_ex.src_label = 'Point'
       AND r_ex.src_key = p.node_key
       AND r_ex.rel_type = 'TAGGED'
 )
 AND EXISTS (
     SELECT 1
     FROM jsonb_array_elements(p.tags) AS cur_elem
     WHERE jsonb_typeof(cur_elem) = 'string'
       AND regexp_replace(
           lower(replace(
               btrim(regexp_replace(
                   cur_elem #>> '{}',
                   E'[ \t\r\n\013\f\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000]+',
                   ' ',
                   'g'
               ), ' '),
               U&'\0130',
               'i' || U&'\0307'
           )),
           '([[:alpha:]])σ(?![[:alpha:]])',
           E'\\1ς',
           'g'
       ) = e.norm
 )
JOIN public.concept tgt
  ON tgt.org_id = e.org_id
 AND tgt.graph_id = e.graph_id
 AND tgt.node_key = e.target_concept_key
FOR SHARE OF p FOR KEY SHARE OF tgt
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx)
DO NOTHING;
