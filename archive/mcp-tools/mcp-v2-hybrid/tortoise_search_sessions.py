# Archived mcp-tool `tortoise_search_sessions` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_search_sessions'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_search_sessions",
        id="surface.search_sessions",
        description="Search indexed agent sessions. Returns Events with narrative_arc snippets.",
        risk="read",
        http_policy=True,
        # #11609: the member SDK method is PRIVATE behind the container; this door
        # answers through it and keeps its own declared list envelope (see
        # `RETIRED_USE_INSTEAD`'s note on the six wrap-envelope doors).
        sdk_method="",  # tortoise_search_knowledge(mode="sessions")
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_search_sessions(query: str, agent: str | None = None, topics: Any = None,
                             after: str | None = None, before: str | None = None,
                             limit: int = 10, offset: int = 0) -> list[dict]:
    """Search indexed agent sessions. Returns Events with narrative_arc snippets.

    after/before bound the search to sessions whose startedAt falls in
    [after, before] (inclusive). Accept ISO-8601 strings (e.g.
    '2026-07-01T00:00:00Z' or '2026-07-31T23:59:59+00:00'); values are
    normalized to UTC. Sessions without startedAt are excluded when a bound
    is set.
    """
    topics = _parse(topics)
    if isinstance(topics, str):
        topics_list = [t.strip() for t in topics.split(",") if t.strip()]
    elif isinstance(topics, list):
        topics_list = topics
    else:
        topics_list = None
    return _safe(_get_org_sdk().search_knowledge, query, mode="sessions",
                 agent=agent, topics=topics_list, after=after, before=before,
                 limit=limit, offset=offset)
