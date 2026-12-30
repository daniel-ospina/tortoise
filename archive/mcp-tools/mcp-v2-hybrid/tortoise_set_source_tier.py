# Archived mcp-tool `tortoise_set_source_tier` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_set_source_tier'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_set_source_tier",
        id="surface.set_source_tier",
        description="Set (or change) a Source's credibility tier (T0-T4). "
                    "Non-destructive — never overwrites sourceKind type strings.",
        risk="destructive",
        http_policy=True,
        sdk_method="set_source_tier",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_set_source_tier(url: str, tier: str) -> dict:
    """Set (or change) a Source's credibility tier (T0-T4). Non-destructive.

    Writes credibilityTier only — never overwrites sourceKind type strings.
    Dirty-marks the inheritance gate + clears the reliability cache so EP and
    reliability reads reflect the new tier promptly.
    """
    return _safe(_get_org_sdk()._set_source_tier, url, tier)
