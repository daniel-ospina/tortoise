-- #15783 / #16191. Stabilize the selected mapping and both endpoints
-- until FK checks finish. Concepts seeded later are handled by the seeder.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15min';

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Object', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.object e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Subject', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.subject e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Point', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.point e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Event', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.event e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_KIND', 'Source', e.node_key, 'Concept', e.kind_concept_id, 0, '{}'::jsonb
FROM public.source e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.kind_concept_id
WHERE e.kind_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;

INSERT INTO public.relation
    (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx, props)
SELECT e.org_id, e.graph_id, 'HAS_GENRE', 'Source', e.node_key, 'Concept', e.genre_concept_id, 0, '{}'::jsonb
FROM public.source e
JOIN public.concept c
  ON c.org_id = e.org_id AND c.graph_id = e.graph_id AND c.node_key = e.genre_concept_id
WHERE e.genre_concept_id IS NOT NULL
FOR SHARE OF e FOR KEY SHARE OF c
ON CONFLICT (org_id, graph_id, rel_type, src_label, src_key, tgt_label, tgt_key, idx) DO NOTHING;
