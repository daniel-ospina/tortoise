# Archived mcp-tool `tortoise_list_topics` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_list_topics'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_list_topics",
        id="surface.list_topics",
        # ⛔ Same rule as `tortoise_entity_profile` above: the description is the
        # caller's next hop, so it names the LIVE multi-hop door, never the retired
        # `tortoise_entity_profile` it used to point at (#12951 fallout).
        description="Fast one-hop neighbor enumeration for an entity — quick discovery and "
                    "navigation. Use for shallow context; for multi-hop filtered BFS use "
                    "tortoise_explore_connections(node_id, hops=...).",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into graph_overview(section=\'topics\'); the handler answers through it
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_list_topics(entity_id: str) -> dict:
    """entityProfile lite for an entity. Returns {id, pointKind, neighbors, neighborCounts}.
    Alias → graph_overview(section='topics', entity_id=...) (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "topics", entity_id=entity_id)
