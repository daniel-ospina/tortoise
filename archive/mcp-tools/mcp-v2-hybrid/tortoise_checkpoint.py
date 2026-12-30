# Archived mcp-tool `tortoise_checkpoint` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_checkpoint'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_checkpoint",
        id="surface.checkpoint",
        description="Session batch save — two-tier dedup (content hash + embedding similarity). "
                    "Returns {filed: N, duplicates: M}.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="checkpoint",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_checkpoint(items: Any,
                        agent_name: str = "checkpoint",
                        threshold: float = 0.95) -> dict:
    """Session batch save — two-tier dedup (content hash + embedding similarity).

    items: [{wing, room, content}, ...]
    agent_name: name for provenance events (default: "checkpoint")
    threshold: cosine similarity for semantic dedup (0.0-1.0).
               Set to 1.0 to disable semantic dedup (hash-only).
    Returns {filed: N, duplicates: M}.
    """
    items = _parse(items)
    # #329 batch cap: a single checkpoint call must not create unbounded nodes
    from tortoise.quota import MAX_CHECKPOINT_ITEMS
    if isinstance(items, list) and len(items) > MAX_CHECKPOINT_ITEMS:
        return _SafeError({"error": f"checkpoint items exceed the batch cap "
                                    f"({MAX_CHECKPOINT_ITEMS})",
                           "code": ERR_QUOTA})
    return _safe(_quota_gated(_get_org_sdk()._checkpoint, "points",
                          abuse_weight=lambda r, a, k: int((r or {}).get("filed") or 0),
                          truth_carried=True), items,
                 agent_name=agent_name, threshold=threshold)
