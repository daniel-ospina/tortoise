# Archived mcp-tool `tortoise_expand_relationships` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_expand_relationships'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_expand_relationships",
        id="surface.expand_relationships",
        description="Full relationship payload for ONE Point, incl. each related point's "
                    "content (the expand side of the #1353 list/expand split — search "
                    "returns bounded state entries; use this to read a neighbor's full "
                    "text on demand).",
        risk="read",
        http_policy=False,
        sdk_method="",  # #11609: the SDK method retired into explore_connections(id, include_content=True); the handler answers through it
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_expand_relationships(point_id: str) -> list[dict]:
    """Full relationship payload for ONE Point, incl. each related point's content.

    #1353 D14 — the expand side of the list/expand split: tortoise_search returns
    bounded state entries (IDs + labels + direction + peer state, no content);
    use this to read a single point's complete relationships, including the
    related points' full text, on demand (single-point fan-out is trivially cheap).
    """
    return _safe(_get_org_sdk().explore_connections, point_id,
                 include_content=True)
