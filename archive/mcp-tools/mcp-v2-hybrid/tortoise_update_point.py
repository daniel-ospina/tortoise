# Archived mcp-tool `tortoise_update_point` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_update_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_update_point",
        id="surface.update_point",
        description="Update properties on a Point. Safe — modifies one Point only. "
                    "validTo takes the same forms as tortoise_create_point: an ISO-8601 "
                    "instant, a declared no-date value ('unknown', TBD, TBA, TBC, N/A, NA, -, "
                    "--, — or ? — stored as no end plus validToPrecision='unknown' and echoed "
                    "back as valid_to_shaped), or None for an OPEN end; an impossible date, a "
                    "month outside 01-12, an epoch as a string or unreadable prose is refused "
                    "naming the repair. Existing rows are never re-validated or migrated "
                    "(#9202).",
        risk="destructive",
        http_policy=True,
        sdk_method="update_knowledge",  # #11609 lane B: the SDK name retired into the container
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_update_point(id: str, props: Any) -> dict:
    """Update properties on a Point. Safe — modifies one Point only."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk().update_knowledge, "points",
                              truth_carried=True), id, **(props or {}))
