# Archived mcp-tool `tortoise_list_batch` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_list_batch'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_list_batch",
        id="surface.list_batch",
        description="Audit one ingest bundle: the stamped artifacts (Points "
                    "created or adopted via dedup + direct edges) carrying the "
                    "given batch_id. Entities/sources are out of stamp scope; "
                    "editorial supersede artifacts are outside audit. "
                    "Completeness holds across rebuild_all.",
        risk="read",
        http_policy=True,
        sdk_method="_list_batch",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_list_batch(batch_id: str) -> dict:
    """Audit one ingest bundle's stamped artifacts (epic #902 A13)."""
    return _safe(_get_org_sdk()._list_batch, batch_id)
