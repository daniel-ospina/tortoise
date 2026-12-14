-- #16191 / #15783. Only metadata in this transaction. No validation scan,
-- index build or backfill while ALTER TABLE holds ACCESS EXCLUSIVE.
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

ALTER TABLE public.concept DROP CONSTRAINT IF EXISTS concept_status_check,
    ADD CONSTRAINT concept_status_check
    CHECK (status IN ('live', 'draft', 'deprecated', 'superseded')) NOT VALID;

-- A historical unknown maps to core:other. A new custom kind must stay NULL.
-- Track that boundary without copying the tables: a constant default fills
-- existing rows from metadata, then DROP DEFAULT leaves new inserts unmarked.
-- If a writer revises a kind before its batch, remember the original once.
-- Explicit concept IDs always win. Source kind and genre change independently.
CREATE OR REPLACE FUNCTION public._skos_16191_capture_kind()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = ''
AS $$
BEGIN
    IF TG_ARGV[0] = 'document_kind' THEN
        NEW._skos_old_genre := NULLIF(OLD.document_kind, '');
    ELSE
        NEW._skos_old_kind := NULLIF(to_jsonb(OLD) ->> TG_ARGV[0], '');
    END IF;
    RETURN NEW;
END $$;

REVOKE ALL ON FUNCTION public._skos_16191_capture_kind()
    FROM PUBLIC, anon, authenticated, service_role, tortoise_record_app;

DO $$
DECLARE
    field record;
    first_install boolean;
BEGIN
    FOR field IN
        SELECT * FROM (VALUES
            ('object',  'object_kind',   'kind'),
            ('subject', 'subject_kind',  'kind'),
            ('point',   'point_kind',    'kind'),
            ('event',   'event_kind',    'kind'),
            ('source',  'source_kind',   'kind'),
            ('source',  'document_kind', 'genre')
        ) AS fields(tbl, legacy, axis)
    LOOP
        -- Full replay must not recapture live rows. A partial replay keeps
        -- the marker already present, including any saved original value.
        SELECT NOT EXISTS (
            SELECT FROM pg_attribute
            WHERE attrelid = format('public.%I', field.tbl)::regclass
              AND attname = field.axis || '_concept_id' AND NOT attisdropped
        ) INTO first_install;
        EXECUTE format(
            'ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS _skos_old_%s text DEFAULT %L',
            field.tbl, field.axis, CASE WHEN first_install THEN '' END);
        EXECUTE format('ALTER TABLE public.%I ALTER COLUMN _skos_old_%s DROP DEFAULT',
                       field.tbl, field.axis);
        EXECUTE format(
            'CREATE OR REPLACE TRIGGER _skos_16191_%1$s BEFORE UPDATE OF %2$I ON public.%3$I '
            'FOR EACH ROW WHEN (OLD._skos_old_%1$s = '''' AND OLD.%2$I IS DISTINCT FROM NEW.%2$I) '
            'EXECUTE FUNCTION public._skos_16191_capture_kind(%2$L)',
            field.axis, field.legacy, field.tbl);
    END LOOP;
END $$;

ALTER TABLE public.object ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.subject ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.point ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.event ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.source ADD COLUMN IF NOT EXISTS kind_concept_id text;
ALTER TABLE public.source ADD COLUMN IF NOT EXISTS genre_concept_id text;
