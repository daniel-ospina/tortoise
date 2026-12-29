# Archived mcp-tool `tortoise_delete` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_delete'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_delete",
        id="surface.delete",
        description="RETIRED — use `tortoise_delete_knowledge(id, dry_run=True)` for "
                    "the preview, then `tortoise_delete_knowledge(id, "
                    "confirmation=<token>)`. Delete one item by id — a Point, a "
                    "relation (operators are Points), a Source, an Object, a "
                    "Subject, or an Event. DESTRUCTIVE and PERMANENT.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_delete(id: str, dry_run: bool = False,
                    confirmation: str | None = None) -> dict:
    """RETIRED name, still served through the #3883 shim (#11609 lane P7).

    The kept delete entry took the approved target's spelling
    (`tortoise_delete_knowledge`); this name forwards to it so a caller of the old
    spelling keeps the SAME preview-then-confirm protocol — not a second, weaker
    delete path. Module-level because the shim resolves handlers by
    `globals()[name]` (#2210).
    """
    return tortoise_delete_knowledge(
        id, dry_run=dry_run, confirmation=confirmation)
