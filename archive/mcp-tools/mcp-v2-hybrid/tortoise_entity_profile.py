# Archived mcp-tool `tortoise_entity_profile` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_entity_profile'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_entity_profile",
        id="surface.entity_profile",
        # ⛔ This description reaches the CALLER (the retired-call message is
        # `RETIRED — use {pointer}. {description}`), so it is a POINTER, not prose:
        # naming a retired sibling sends the caller into a second hop that resolves
        # nowhere (#12948 review F1, #12951 fallout). It names the live shallow door
        # `tortoise_list_topics` itself retired into, not the retired name.
        description="Multi-hop BFS from an entity with optional filters (pointKind, "
                    "confidenceMin) — full neighborhood categorized by node type. Use for deep "
                    'entity analysis; for a fast neighbor list use '
                    'tortoise_list_knowledge(kind="topic", entity_id=...).',
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (calls navigation.entityProfile)
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_entity_profile(entity_id: str, hops: int = 2,
                             graph_name: str = "tortoise",
                             pointKind: str | None = None,
                             confidenceMin: float | None = None) -> dict:
    """Entity-centric traversal — BFS from entity node, categorize connected nodes.

    Returns {entity: {...}, connected: {points, operators, documents, events,
    subjects, objects, sessions, other}} — every bucket always present, and each
    neighbour filed under the ONE bucket its type declares (#15097; the mapping
    is the ontology's, `docs/ONTOLOGY.md` §2). ⛔ A `:Source` is NEVER a `point`
    (a document IS a Source — D10/§4.4) and an OPERATOR is filed under
    `operators`, not presented as a peer belief: before #15097 every label the
    walk did not recognise fell through to `points`, so a claim with provenance
    read as "no connections" to a caller reading the typed buckets.
    Optional filters: pointKind, confidenceMin.
    """
    from tortoise.navigation import entityProfile
    proj = _get_org_sdk()._get_proj()
    # #236: HTTP mode ignores the USER-SUPPLIED graph_name — org graph
    # authoritative (cross-tenant injection guard). Stdio honors it (operator
    # use). #9340: the graph the call SELECTED still wins over the workspace
    # default, or this tool advertises an argument it then ignores.
    if _transport_mode.get() == "http":
        graph_name = _dispatch_graph_name()
    return _safe(entityProfile, proj.db, graph_name, entity_id,
                  hops=hops, pointKind=pointKind, confidenceMin=confidenceMin)
