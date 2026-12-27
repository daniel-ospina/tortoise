# Archived mcp-tool `tortoise_create_source` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_source'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_source",
        id="surface.create_source",
        description="Create a Source node for provenance (document, web, db, etc.). "
                    "Sources track content origin — url is the permalink key. "
                    "tier (T0-T4 / legacy alias) stores the credibility tier; "
                    "sourceDate is the evidence-age clock.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="create_source",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_source(url: str, sourceKind: str, tier: str | None = None,
                           sourceDate: str | None = None, props: Any = None) -> dict:
    """Create a Source node for provenance (document, web, db, etc.).

    Sources track content origin — url is the permalink key. Points link to
    Sources via extractedFrom edge (Ontology v2.5). ``tier`` (T0-T4) stores the
    credibility tier on ``credibilityTier`` (dual-write with tier-form
    sourceKind); ``sourceDate`` is the evidence-age clock for recency decay.
    """
    props = _parse(props) or {}
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # tier/sourceDate are first-class kwargs (#398) — pop from props if a legacy
    # caller passed them there (kwarg wins; avoids TypeError on splat).
    props.pop("tier", None)
    props.pop("sourceDate", None)
    return _safe(_quota_gated(_get_org_sdk()._create_source, "points",
                              truth_carried=True), url, sourceKind,
                 tier=tier, sourceDate=sourceDate, **props)
