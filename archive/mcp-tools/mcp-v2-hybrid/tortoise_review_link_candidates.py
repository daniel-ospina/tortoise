# Archived mcp-tool `tortoise_review_link_candidates` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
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
ARCHIVED_SYMBOL = 'tortoise_review_link_candidates'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_review_link_candidates",
        id="surface.review_link_candidates",
        description="Connections found but not made — READ-ONLY (#4282 row 10). kind: "
                    "connections (default) = related-but-missing suggestions and "
                    "illogical/stale links, mode=add|prune|both with an optional scope; "
                    "dedup = the deduplication review queue (candidate_type=content|entity); "
                    "cross_lens = unverified cross-source candidate pairs. Nothing here "
                    "writes: accept a candidate by calling link_entities with its two "
                    "endpoints.",
        risk="read",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="review_link_candidates",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_review_link_candidates(kind: str = "connections",
                                    mode: str = "both",
                                    scope: str | None = None,
                                    candidate_type: str = "content",
                                    limit: int | None = None,
                                    threshold: float | None = None) -> Any:
    """Connections found but not made — READ-ONLY (#4282 row 10).

    kind: connections | dedup | cross_lens. Nothing here writes; accepting a
    candidate is `link_entities` with its two endpoints.

    `limit` bounds every arm; omitted (the default) keeps each arm's own bound,
    which is what the SDK container documents at `review_link_candidates`.
    """
    return _safe(
        _get_org_sdk().review_link_candidates, kind, mode=mode, scope=scope,
        candidate_type=candidate_type, limit=limit, threshold=threshold)
