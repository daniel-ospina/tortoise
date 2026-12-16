-- #15783 / #16191. No metadata locks during validation or backfill.
-- Target the inference flag to run the same resolver as a live write.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';

ALTER TABLE public.concept VALIDATE CONSTRAINT concept_status_check;

UPDATE public.object SET _skos_kind_auto = true
WHERE kind_concept_id IS NULL AND _skos_kind_auto IS NULL
  AND btrim(object_kind, public._skos_16191_whitespace()) <> '';

UPDATE public.subject SET _skos_kind_auto = true
WHERE kind_concept_id IS NULL AND _skos_kind_auto IS NULL
  AND btrim(subject_kind, public._skos_16191_whitespace()) <> '';

UPDATE public.event SET _skos_kind_auto = true
WHERE kind_concept_id IS NULL AND _skos_kind_auto IS NULL
  AND btrim(event_kind, public._skos_16191_whitespace()) <> '';

UPDATE public.source SET _skos_kind_auto = true
WHERE kind_concept_id IS NULL AND _skos_kind_auto IS NULL
  AND btrim(source_kind, public._skos_16191_whitespace()) <> '';

UPDATE public.source SET _skos_genre_auto = true
WHERE genre_concept_id IS NULL AND _skos_genre_auto IS NULL
  AND btrim(document_kind, public._skos_16191_whitespace()) <> '';

-- One call per migration so committed batches release their row locks.
-- Avoid an API or privileges crossing the migration boundary. The invoker
-- runs under the migration role and the cleanup file removes the function.
CREATE OR REPLACE FUNCTION public._skos_16191_points(batch_size integer)
RETURNS void LANGUAGE sql SECURITY INVOKER SET search_path = ''
AS $$
WITH batch AS (
    SELECT org_id, graph_id, node_key FROM public.point
    WHERE kind_concept_id IS NULL
      AND _skos_kind_auto IS NULL
      AND btrim(point_kind, public._skos_16191_whitespace()) <> ''
    LIMIT batch_size
    FOR NO KEY UPDATE SKIP LOCKED
)
UPDATE public.point p SET _skos_kind_auto = true
FROM batch b
WHERE (p.org_id, p.graph_id, p.node_key) = (b.org_id, b.graph_id, b.node_key)
  AND p.kind_concept_id IS NULL;
$$;

REVOKE ALL ON FUNCTION public._skos_16191_points(integer)
    FROM PUBLIC, anon, authenticated, service_role, tortoise_record_app;
