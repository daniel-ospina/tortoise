# Archived mcp-tool `tortoise_events_poll` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_events_poll'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_events_poll",
        id="surface.events_poll",
        description="RETIRED — use `tortoise_poll_events(after=..., types=..., "
                    "limit=...)`. Poll graph/claim events after an opaque cursor "
                    "(at-least-once); returns {events, next_cursor}.",
        risk="read",
        http_policy=True,
        sdk_method="poll_events",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_events_poll(after: str | None = None, types: Any = None,
                         limit: int = 100) -> dict:
    """RETIRED name, still served through the #3883 shim (#11609 lane P7).

    The approved target row 8 is `poll_events`, and this door's whole body is
    `tortoise_poll_events` — so the retirement loses no capability and the shim
    answers byte-identically. Kept as a module-level function because
    `build_retired_tools`/`FastMCPAdapter` resolve a handler by `globals()[name]`
    (#2210): a retired name with no function would be advertised and not served.
    """
    return tortoise_poll_events(after=after, types=types, limit=limit)
