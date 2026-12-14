-- #16191. Drain overflow and any rows skipped under contention. Never
-- mark this version applied if a writer still holds an eligible row.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';
SELECT public._skos_16191_points(NULL);

DO $$
BEGIN
    IF EXISTS (
        SELECT FROM public.point
        WHERE kind_concept_id IS NULL
          AND _skos_old_kind IS NOT NULL
          AND btrim(COALESCE(NULLIF(_skos_old_kind, ''), point_kind)) <> ''
    ) THEN
        RAISE EXCEPTION 'Historical point kinds still pending, retry the migration'
            USING ERRCODE = '55P03';
    END IF;
END $$;
