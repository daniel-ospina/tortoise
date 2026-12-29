# Archived mcp-tool `tortoise_stale` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_stale'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_stale",
        id="surface.stale",
        description="Find Points not updated in N days. Returns {stale, count, cutoff, limit}.",
        risk="read",
        http_policy=True,
        # ⛔ `stale_points` did NOT retire (#12951 review P3): the owner's narrow-alias
        # row names `stale`, the TOOL, not this method name, so no approving region
        # authorises its retirement and it stays public in `sdk.py`. The empty binding
        # is a different fact — this door answers through the orientation container
        # (`graph_overview(section='stale')`), which dispatches to `stale_points`, so
        # there is no single SDK method for the row to name.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_stale(days: int = 30, limit: int = 50) -> dict:
    """Find Points not updated in N days. Returns {stale, count, cutoff, limit}.
    Alias → graph_overview(section='stale', days=, limit=) (epic #888 W3)."""
    return _safe(_get_org_sdk().graph_overview, "stale", days=days, limit=limit)
