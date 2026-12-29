# Archived mcp-tool `tortoise_explore_connections` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_explore_connections'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_explore_connections",
        id="surface.explore_connections",
        description="Walk outward from a node through its links (#4282 row 8). "
                    "node_id = the entity-centric BFS from that node, neighbours "
                    "categorised by layer; node_id + include_content = the full "
                    "payload for one Point, every neighbour's text included; query = "
                    "resolve a natural-language query to the node it names, then walk "
                    "from it. hops bounds the walk (default 2). Every neighbour from "
                    "the BFS arm carries the traversed edge: _relationship (its "
                    "type), _idx, and _from/_to (#14852) — the edge's two endpoint "
                    "ids in the edge's own order, so which way it runs is readable "
                    "from the reply and not only from the order the nodes are listed "
                    "in. _from/_to are orientation-exact at any depth; a direction "
                    "token would not be, because a depth-2 neighbour's edge is "
                    "relative to the depth-1 node rather than to the one you asked "
                    "about.",
        risk="read",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="explore_connections",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_explore_connections(node_id: str | None = None,
                                 query: str | None = None,
                                 hops: int = 2,
                                 include_content: bool = False,
                                 point_kind: str | None = None,
                                 confidence_min: float | None = None) -> Any:
    """Walk outward from a node through its links (#4282 row 8).

    node_id | node_id + include_content (the expand payload) | query (resolve a
    name, then walk from it). `hops` bounds the walk.
    """
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # the walk arms return a LIST and ship `{"result": [...]}` as
    # `tortoise_expand_relationships` did; the `error`/`entityProfile` mappings
    # pass through untouched.
    return _row_section_envelope(_safe(
        _get_org_sdk().explore_connections, node_id, query=query, hops=hops,
        include_content=include_content, point_kind=point_kind,
        confidence_min=confidence_min))
