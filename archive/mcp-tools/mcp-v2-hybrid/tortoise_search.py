# Archived mcp-tool `tortoise_search` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  removed by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break with actionable replacement error, archived for recoverability
# source:  tortoise/tool_registry.py @ 385aa763e7e730313026041fc4dfc3ead9943d4e
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'mcp-tool'
ARCHIVED_SYMBOL = 'tortoise_search'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_search",
        id="surface.search",
        # ⛔ THE POINTER IN THIS SERVED TEXT MUST RESOLVE (#11609 lane P12 review,
        # finding 4). It said "for exact structural/filter queries use tortoise_query",
        # and P12 ARCHIVED that name — it is in neither registry, so the row this text
        # points at answers `unknown tool`. `tortoise_query`'s own retired forwarders
        # (`tortoise_paginated_query`, `tortoise_query_points_by_tag`) name this same
        # container arm, which is why the container is what the sentence names.
        description="Hybrid semantic search — FTS + vector + structural RRF fusion with EP "
                    "confidence annotation. Use when matching by MEANING (natural-language "
                    "query); for exact structural/filter queries use "
                    "tortoise_search_knowledge(mode='full_text', kind=..., ...). "
                    "Full-scan mode: omit query, set kind → all Points of kind.",
        risk="read",
        http_policy=True,
        sdk_method="_tortoise_fts_query",
        rest_spec=RestSpec(method="GET", path="/v1/search"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_search(query: str | None = None, kind: str | None = None,
                    threshold: float = 0.0, limit: int = 10,
                    min_confidence: float = 0.0,
                    order_by: str = "relevance",
                    entity_type: str = "point",
                    relationship_filter: str | None = None,
                    traversal_path: str | None = None) -> list[dict]:
    """Hybrid search with RRF fusion + EP annotation.

    entity_type: 'point' (default), 'event', 'subject', 'document', 'object', 'operator', or 'source'.
    Full-scan mode: omit query, set kind → all Points of kind (current-view
    by default — terminal statuses retracted/superseded/outdated/archived/
    deprecated excluded, #1391; the SDK tortoise_fts_query exposes
    include_terminal=True for the complete supersede-structure view).
    Best-match mode: provide query → RRF fusion of FTS + vector + structural.

    Two question shapes are answered from STATE instead of from the words, because
    their answer is a population and not a match set (#13557/#13558):
    a commitment question ("current commitments", "what are we committed to")
    reads the live commitments by KIND + STAGE — so it returns a plan/goal/target
    whose text never says "commitment" — and an ending question ("has anything
    been withdrawn", "what ended") reads the ended records, each with how it
    ended (its lifecycle word, the successor it names, or its terminal stage and
    outcome). No new argument and no new tool is needed for the ending question:
    the sentence reaches it. ⛔ THE COMMITMENT ONE HAS A FAMILY BOUNDARY, and it is
    a real caller obligation: the commitment kinds are OBJECT kinds (ONTOLOGY §5),
    so this call must pass `entity_type='object'` to receive them — with this
    tool's default `entity_type='point'` a commitment question still returns
    Points (the capstone's own Q1 point read, which already answered with the live
    claims). A single call does not return both families. The route is also taken
    only for a plain question: pass any retrieval knob (`threshold`,
    `min_confidence`, `order_by`, …) and this stays the relevance read it always
    was.

    ⛔ AND THE BOUNDARY IS THE WHOLE QUESTION, inclusive of what it must give up:
    the sentence is matched as a SHAPE, so an ending question with a trailing
    adverb or an added constraint keeps the relevance read instead of routing —
    `what has ended recently`, `have any claims been retracted in Q3` and
    `which claims were retracted by legal` are all RELEVANCE reads. That is
    deliberate, not an oversight: the population read cannot apply a narrowing,
    so routing would serve the whole ended set as if the caller's `in Q3` had
    been honoured. If you want the population, ask the question in its
    unqualified form (`what ended`, `have any claims been retracted`); if you want
    the narrowing applied, keep the qualified wording and this is the relevance
    read you asked for.

    Point results annotated with EP breakdown. confidence_mean is THE point's
    confidence (belief mean α/(α+β): persisted posterior when EP has run,
    else persisted prior mean) — and ``null`` with ``ep.ep_state: "absent"``
    when NOTHING is persisted, because there is then no belief to report.
    Never the neutral Beta(1,1) 0.5, which made "no evidence" and "a measured
    symmetric coin flip" the same number (#11702); ``tortoise_get_confidence``
    remains the EP prior read and still answers 0.5 for that case. contention
    is the structural edge-ratio family (a different quantity). min_confidence
    filters on confidence_mean (belief); defaults to 0.0 (no filter, and an
    absent claim is kept — any floor ABOVE 0.0 excludes it, since it has no
    number to clear it with).

    relationship_filter: 'predicate:target_id' — only return points connected to
        target_id via an operator with label=predicate
        (e.g., 'addresses:customerSegment-1').
    traversal_path: 'FromKind→ToKind' — only return points that participate in
        a relationship path of the form FromKind→ToKind (e.g., 'Product→Feature').

    order_by (#25, #560):
      - 'relevance' (default): pure RRF fusion order (FTS + vector + structural).
      - 'confidence': sort by the PERSISTED EP confidence (n.confidence — the
        same belief mean ep.confidence_mean carries, post-#2206).
      - 'graph': graph-informed rerank — weighted fusion of similarity +
        persisted EP confidence + operator connectivity + 30-day recency decay
        (tortoise.ranking.GraphRanker). Results annotated with a
        'graph_ranking' breakdown {similarity, graph_boost, recency_boost,
        final_score, variance, contested}.

    Contestation is surfaced, never scored: contested claims carry
    ep.contested=true + ep.variance (real EP posterior variance from persisted
    α/β) but are ranked exactly like any other claim with the same confidence
    (#580/#583).

    Note: threshold default changed from 0.3 (Phase 0 semantic search) to 0.0.
    RRF scores are rank-based (0.01-0.05 range typical), not cosine similarity (0-1).
    Use threshold > 0 to filter out very weak matches; the old 0.3 default would
    reject nearly all RRF results. (#20)
    """
    return _safe(_get_org_sdk()._tortoise_fts_query, query, kind=kind,
                 threshold=threshold, limit=limit,
                 entity_type=entity_type,
                 min_confidence=min_confidence, order_by=order_by,
                 relationship_filter=relationship_filter,
                 traversal_path=traversal_path)
