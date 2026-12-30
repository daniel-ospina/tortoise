# Archived mcp-tool `tortoise_summarize_structure` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_summarize_structure'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_summarize_structure",
        id="surface.summarize_structure",
        description="Structure summary — points on the graph across ALL point "
                    "kinds (#2205). Returns {total, operators, gate0_jtbds.."
                    "gate4_requirements, gate_total}: total counts non-operator "
                    "Points of every kind (not just the product-strategy gates), "
                    "operators is reported separately, gate keys stay the "
                    "gate-kind breakdown, gate_total is the gate subtotal.",
        risk="read",
        http_policy=True,
        sdk_method="_summarize_structure",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_summarize_structure() -> dict:
    """Structure summary — points on the graph across ALL point kinds (#2205).
    Returns {total, operators, gate0_jtbds..gate4_requirements, gate_total}.
    total counts every non-operator kind (statements, observations, decisions,
    ...), not just the product-strategy gates; operators is reported
    separately. Alias → graph_overview(section='structure') (epic #888 W3)."""
    return _safe(_get_org_sdk()._summarize_structure)
