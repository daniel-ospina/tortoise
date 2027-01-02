-- Migration 20270102043000: tenant-scoped talking point listing (#18075).
-- Under tenant RLS the JSON extraction cannot be pushed into a general
-- expression index. Keep both spellings in one small per-graph index so
-- overlapping rows appear once, even for legacy-only or conflicting kinds.
CREATE INDEX IF NOT EXISTS idx_point_talking_points
    ON public.point (org_id, graph_id)
    WHERE point_kind = ANY (ARRAY['marketing:talkingPoint'])
       OR props ->> 'kind' = ANY (ARRAY['marketing:talkingPoint']);
