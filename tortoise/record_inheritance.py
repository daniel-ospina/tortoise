"""Bounded source-inheritance reads on the SDK's scoped record cursor."""

from __future__ import annotations

from .commit_schema import SPAN_OFFSET_MAX


class InheritanceReader:
    def __init__(self, sdk, tenant):
        self.sdk = sdk
        self.tenant = tenant

    def rows(self, sql, *args):
        with self.sdk._scoped_pg_record(self.tenant[0]) as (_, cur):
            cur.execute(sql, (*self.tenant, *args))
            return cur.fetchall()

    # Only the author-set triple is durable. Derived EP fields and the
    # inheritance timestamp belong to the cache and cannot be queried here.
    _attachments = """
        FROM public.point p
        JOIN public.relation r ON r.org_id=p.org_id AND r.graph_id=p.graph_id
            AND r.src_label='Point' AND r.src_key=p.node_key
            AND r.rel_type='extractedFrom' AND r.tgt_label='Source'
        JOIN public.source s ON s.org_id=r.org_id AND s.graph_id=r.graph_id
            AND s.node_key=r.tgt_key
        WHERE p.org_id=%s AND p.graph_id=%s AND p.node_key=ANY(%s)
            AND p.is_operator IS NOT TRUE
            AND p.point_kind IS DISTINCT FROM 'assessment'
    """

    def candidates(self, ids):
        candidates = self.rows(
            "SELECT DISTINCT p.node_key "
            + self._attachments
            + """
            AND (p.baseline_source IS NULL OR p.baseline_alpha IS NULL
                 OR p.baseline_beta IS NULL OR p.props->>'credibility' IS NOT NULL)
        """,
            ids,
        )

        if not candidates:
            return []
        # A clean inherited cache prior has no durable timestamp. Preserve
        # the resident gate even if all of its source edges were evicted.
        frozen = self.sdk._get_proj().g.ro_query(
            "MATCH (n:Point) WHERE n.id IN $ids AND n.baseline_set = true "
            "AND n.ep_alpha IS NOT NULL AND n.ep_beta IS NOT NULL "
            "AND NOT (coalesce(n.baseline_source, '') = 'inherited-from-source' "
            "         AND n.inherited_at IS NULL) "
            "AND NOT (coalesce(n.baseline_source, '') = 'set-by-author' "
            "         AND n.credibility IS NOT NULL) RETURN n.id",
            params={"ids": [r[0] for r in candidates]},
        ).result_set
        blocked = {r[0] for r in frozen}
        return [r for r in candidates if r[0] not in blocked]

    def sources(self, ids):
        return self.rows(
            """
            SELECT p.node_key, s.url, s.credibility_tier, s.source_kind,
                s.source_date, s.ingested_at, p.baseline_source, NULL,
                s.canonical_url, p.props->>'credibility', s.kind_concept_id,
                s.props->>'originEventId', s.props->>'originSourceUrl',
                s.props->>'messageId', s.props->>'inReplyTo',
                s.props->'emailReferences', s.props->>'speaker', s.title,
                s.summary, s.id, p.quote, p.span_start, p.span_end, p.speaker,
                p.content, p.baseline_alpha, p.baseline_beta,
                p.props->'baseline_system_default'
        """
            + self._attachments,
            ids,
        )

    def assessments(self, urls):
        return self.rows(
            """
            SELECT target_source, assessor, props->>'score',
                   coalesce(props->>'assessorReputation','0.5'), created_at
            FROM public.point WHERE org_id=%s AND graph_id=%s
              AND point_kind='assessment' AND outdated IS NOT TRUE
              AND target_source=ANY(%s)
        """,
            urls,
        )

    # Source coordinates are immutable ids on current records. The clustering
    # and carrier algorithms consume URLs on both sides of the edge.
    _edges = """
        SELECT a.url, b.url FROM public.relation r
        JOIN public.source a ON a.org_id=r.org_id AND a.graph_id=r.graph_id
            AND a.node_key=r.src_key
        JOIN public.source b ON b.org_id=r.org_id AND b.graph_id=r.graph_id
            AND b.node_key=r.tgt_key
        WHERE r.org_id=%s AND r.graph_id=%s
            AND r.src_label='Source' AND r.tgt_label='Source'
    """

    def copies(self, urls):
        return self.rows(
            self._edges
            + """
            AND r.rel_type='wasDerivedFrom'
            AND (a.url=ANY(%s) OR b.url=ANY(%s)) LIMIT 2000
        """,
            urls,
            urls,
        )

    def references(self, urls):
        return self.rows(
            self._edges
            + """
            AND r.rel_type='references' AND a.url=ANY(%s)
        """,
            urls,
        )

    def spans(self, urls, cached_ids):
        rows = self.rows(
            """
            WITH scope(org_id, graph_id) AS (VALUES (%s, %s)),
            candidates AS (
                SELECT unnest(%s::text[]) AS node_key
                UNION
                SELECT p.node_key
                FROM scope JOIN public.source s USING (org_id, graph_id)
                JOIN public.relation r ON r.org_id=s.org_id AND r.graph_id=s.graph_id
                  AND r.tgt_label='Source' AND r.tgt_key=s.node_key
                  AND r.rel_type='extractedFrom' AND r.src_label='Point'
                JOIN public.point p ON p.org_id=r.org_id AND p.graph_id=r.graph_id
                  AND p.node_key=r.src_key
                WHERE s.url=ANY(%s) AND p.quote IS NOT NULL
                  AND p.span_start IS NOT NULL AND p.span_end IS NOT NULL
            )
            SELECT p.node_key, array_agg(DISTINCT s.url), p.quote, p.span_start, p.span_end
            FROM scope JOIN public.point p USING (org_id, graph_id)
            JOIN candidates USING (node_key)
            JOIN public.relation r ON r.org_id=p.org_id AND r.graph_id=p.graph_id
              AND r.src_label='Point' AND r.src_key=p.node_key
              AND r.rel_type='extractedFrom' AND r.tgt_label='Source'
            JOIN public.source s ON s.org_id=r.org_id AND s.graph_id=r.graph_id
              AND s.node_key=r.tgt_key
            GROUP BY p.org_id, p.graph_id, p.node_key, p.quote, p.span_start, p.span_end
        """,
            cached_ids,
            urls,
        )

        return [
            (point_id, sources, quote, _span_offset(start), _span_offset(end))
            for point_id, sources, quote, start, end in rows
        ]


def _span_offset(value: str | None) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal() or len(value) > 19:
        return None
    offset = int(value)
    return offset if offset <= SPAN_OFFSET_MAX else None


def merge_sources(rows, records):
    """Source ids are optional, so fall back to the URL for legacy nodes."""
    seen = {(r[0], r[19] or r[1]) for r in rows}
    for row in records:
        key = row[0], row[19] or row[1]
        if key not in seen and any(row[i] is not None for i in (2, 3, 10)):
            rows.append(row[:25])
            seen.add(key)
