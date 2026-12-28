-- ============================================================================
-- Migration 20261227020000: post-signup attribution storage (D8, #17566)
-- ----------------------------------------------------------------------------
-- Authoritative store for the first post-signup onboarding answer:
--   public.org_attribution        — one answer per (org_id, question_version),
--                                   service-role only (RLS), canonical
--                                   attribution source + optional detail/free text.
--   public.org_attribution_shown  — per-auth-session "prompt rendered" receipt
--                                   (opaque session hash), service-role only, so
--                                   onboarding_attribution_shown is emitted once
--                                   per org + version + session across workers.
--
-- The reference D8 DDL was applied to the hosted project from
-- premise-labs#667 (growth/gtm/posthog-warehouse/supabase/org_attribution.sql).
-- This file is safe on a fresh database AND re-applied twice over that
-- pre-existing table: it uses IF NOT EXISTS, verifies existing columns /
-- defaults / keys / checks and RAISES on drift, preserves rows, and never
-- touches growth_analytics views.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.org_attribution (
    org_id                  text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    question_version        text NOT NULL DEFAULT 'd8_v1',
    attribution_source      text NOT NULL DEFAULT 'unknown' CHECK (attribution_source IN (
                                'x', 'linkedin', 'word_of_mouth', 'search', 'github',
                                'blog_docs', 'newsletter', 'community', 'event',
                                'ai_assistant', 'podcast_video', 'other',
                                'prefer_not_to_say', 'unknown'
                            )),
    attribution_detail      text,
    attribution_free_text   text,
    answered_at             timestamptz,
    skipped_at              timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, question_version),
    CONSTRAINT org_attribution_answer_or_skip
        CHECK ((answered_at IS NOT NULL) <> (skipped_at IS NOT NULL))
);

-- Fail visibly on schema drift instead of silently accepting a shape the
-- service-role write path / CHECK constraints cannot back.
DO $$
DECLARE
    v_cols text[];
    v_checks integer;
BEGIN
    SELECT array_agg(c.column_name ORDER BY c.ordinal_position)
      INTO v_cols
      FROM information_schema.columns c
     WHERE c.table_schema = 'public' AND c.table_name = 'org_attribution';
    IF v_cols IS DISTINCT FROM ARRAY[
        'org_id', 'question_version', 'attribution_source', 'attribution_detail',
        'attribution_free_text', 'answered_at', 'skipped_at', 'created_at', 'updated_at'
    ] THEN
        RAISE EXCEPTION 'org_attribution migration drift: unexpected columns %', v_cols;
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'org_id' AND data_type = 'text'
           AND is_nullable = 'NO' AND column_default IS NULL
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: org_id column';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'question_version' AND data_type = 'text'
           AND is_nullable = 'NO' AND column_default LIKE '%d8_v1%'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: question_version column/default';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'attribution_source' AND data_type = 'text'
           AND is_nullable = 'NO' AND column_default LIKE '%unknown%'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: attribution_source column/default';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'attribution_detail' AND data_type = 'text'
           AND is_nullable = 'YES' AND column_default IS NULL
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: attribution_detail column';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'attribution_free_text' AND data_type = 'text'
           AND is_nullable = 'YES' AND column_default IS NULL
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: attribution_free_text column';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'answered_at' AND data_type = 'timestamp with time zone'
           AND is_nullable = 'YES' AND column_default IS NULL
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: answered_at column';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'skipped_at' AND data_type = 'timestamp with time zone'
           AND is_nullable = 'YES' AND column_default IS NULL
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: skipped_at column';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'created_at' AND data_type = 'timestamp with time zone'
           AND is_nullable = 'NO' AND column_default LIKE '%now()%'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: created_at column/default';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name = 'org_attribution'
           AND column_name = 'updated_at' AND data_type = 'timestamp with time zone'
           AND is_nullable = 'NO' AND column_default LIKE '%now()%'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: updated_at column/default';
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution'
           AND con.contype = 'p'
           AND pg_get_constraintdef(con.oid) = 'PRIMARY KEY (org_id, question_version)'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: primary key is not (org_id, question_version)';
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution'
           AND con.contype = 'f'
           AND pg_get_constraintdef(con.oid)
               ~ '^FOREIGN KEY \(org_id\) REFERENCES (public\.)?organizations\(id\) ON DELETE CASCADE$'
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: FK to organizations(id) ON DELETE CASCADE missing';
    END IF;

    SELECT count(*) INTO v_checks
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
      JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
     WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution'
       AND con.contype = 'c';
    IF v_checks <> 2 THEN
        RAISE EXCEPTION 'org_attribution migration drift: expected 2 CHECK constraints, found %', v_checks;
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution'
           AND con.contype = 'c'
           AND (
               regexp_replace(lower(pg_get_constraintdef(con.oid)),
                              '[[:space:]]+', '', 'g')
                   ~ '^check\(+\(answered_atisnotnull\)<>\(skipped_atisnotnull\)\)+$'
               OR regexp_replace(lower(pg_get_constraintdef(con.oid)),
                                 '[[:space:]]+', '', 'g')
                   ~ '^check\(+\(skipped_atisnotnull\)<>\(answered_atisnotnull\)\)+$'
           )
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: answer-or-skip XOR CHECK missing';
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution'
           AND con.contype = 'c'
           AND pg_get_constraintdef(con.oid)
               ~ '^CHECK \(\(+attribution_source = ANY \(ARRAY\[[^]]+\]\)\)+\)$'
           AND COALESCE((
               SELECT bool_and(btrim(elem) ~ '^''[a-z_]+''(::text)?$')
                      AND array_agg(
                              regexp_replace(
                                  regexp_replace(btrim(elem), '::text$', ''),
                                  '^''|''$', '', 'g'
                              )
                              ORDER BY regexp_replace(
                                  regexp_replace(btrim(elem), '::text$', ''),
                                  '^''|''$', '', 'g'
                              )
                          ) = ARRAY[
                              'ai_assistant', 'blog_docs', 'community', 'event',
                              'github', 'linkedin', 'newsletter', 'other',
                              'podcast_video', 'prefer_not_to_say', 'search',
                              'unknown', 'word_of_mouth', 'x'
                          ]::text[]
                 FROM unnest(
                          string_to_array(
                              substring(
                                  pg_get_constraintdef(con.oid)
                                  FROM '^CHECK \(\(+attribution_source = ANY \(ARRAY\[([^]]+)\]\)\)+\)$'
                              ),
                              ','
                          )
                      ) AS elem
           ), false)
    ) THEN
        RAISE EXCEPTION 'org_attribution migration drift: canonical source CHECK missing';
    END IF;
END $$;

ALTER TABLE public.org_attribution ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_attribution FROM anon, authenticated, public;
GRANT ALL ON public.org_attribution TO service_role;

DROP POLICY IF EXISTS org_attribution_service_role_all ON public.org_attribution;
CREATE POLICY org_attribution_service_role_all ON public.org_attribution
    FOR ALL TO service_role USING (true) WITH CHECK (true);

CREATE OR REPLACE FUNCTION public.touch_org_attribution_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_org_attribution_updated_at ON public.org_attribution;
CREATE TRIGGER trg_org_attribution_updated_at
    BEFORE UPDATE ON public.org_attribution
    FOR EACH ROW EXECUTE FUNCTION public.touch_org_attribution_updated_at();

CREATE INDEX IF NOT EXISTS idx_org_attribution_answered_at
    ON public.org_attribution (answered_at DESC);
CREATE INDEX IF NOT EXISTS idx_org_attribution_updated_at
    ON public.org_attribution (updated_at DESC);

-- Per-auth-session shown receipt: the shown event is emitted once per org +
-- question version + auth session across workers, with NO placeholder row in
-- org_attribution. The session identifier is stored only as a SHA-256 hash.
CREATE TABLE IF NOT EXISTS public.org_attribution_shown (
    org_id                  text NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
    question_version        text NOT NULL DEFAULT 'd8_v1',
    session_hash            text NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, question_version, session_hash)
);

DO $$
DECLARE
    v_cols text[];
BEGIN
    SELECT array_agg(c.column_name ORDER BY c.ordinal_position)
      INTO v_cols
      FROM information_schema.columns c
     WHERE c.table_schema = 'public' AND c.table_name = 'org_attribution_shown';
    IF v_cols IS DISTINCT FROM ARRAY[
        'org_id', 'question_version', 'session_hash', 'created_at'
    ] THEN
        RAISE EXCEPTION 'org_attribution_shown migration drift: unexpected columns %', v_cols;
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution_shown'
           AND con.contype = 'p'
           AND pg_get_constraintdef(con.oid)
               = 'PRIMARY KEY (org_id, question_version, session_hash)'
    ) THEN
        RAISE EXCEPTION 'org_attribution_shown migration drift: primary key is not (org_id, question_version, session_hash)';
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
         WHERE nsp.nspname = 'public' AND rel.relname = 'org_attribution_shown'
           AND con.contype = 'f'
           AND pg_get_constraintdef(con.oid)
               ~ '^FOREIGN KEY \(org_id\) REFERENCES (public\.)?organizations\(id\) ON DELETE CASCADE$'
    ) THEN
        RAISE EXCEPTION 'org_attribution_shown migration drift: FK to organizations(id) ON DELETE CASCADE missing';
    END IF;
END $$;

ALTER TABLE public.org_attribution_shown ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.org_attribution_shown FROM anon, authenticated, public;
GRANT ALL ON public.org_attribution_shown TO service_role;

DROP POLICY IF EXISTS org_attribution_shown_service_role_all ON public.org_attribution_shown;
CREATE POLICY org_attribution_shown_service_role_all ON public.org_attribution_shown
    FOR ALL TO service_role USING (true) WITH CHECK (true);
