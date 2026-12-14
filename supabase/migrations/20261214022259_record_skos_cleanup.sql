-- #16191. Retire migration-only state in a short metadata transaction.
SET LOCAL lock_timeout = '500ms';
SET LOCAL statement_timeout = '3s';

DO $$
DECLARE
    tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['object', 'subject', 'point', 'event', 'source']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS _skos_16191_kind ON public.%I', tbl);
        EXECUTE format('ALTER TABLE public.%I DROP COLUMN IF EXISTS _skos_old_kind', tbl);
    END LOOP;
END $$;
DROP TRIGGER IF EXISTS _skos_16191_genre ON public.source;
ALTER TABLE public.source DROP COLUMN IF EXISTS _skos_old_genre;
DROP FUNCTION IF EXISTS public._skos_16191_capture_kind();
DROP FUNCTION IF EXISTS public._skos_16191_points(integer);
