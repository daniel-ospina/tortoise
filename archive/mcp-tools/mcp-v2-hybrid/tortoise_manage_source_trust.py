# Archived mcp-tool `tortoise_manage_source_trust` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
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
ARCHIVED_SYMBOL = 'tortoise_manage_source_trust'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_manage_source_trust",
        id="surface.manage_source_trust",
        description="Set how far a source is trusted (#4282 row 18). Dispatch is BY "
                    "ARGUMENT: `tier=` (T0-T4) sets the credibility tier; `score=` with "
                    "`assessor=` and `rationale=` records an assessment (a "
                    "reputation-weighted Statement Point). Passing both is refused — "
                    "they are different writes. The one trust door — both former arms "
                    "(set a tier, or record a scored assessment) live here. Reads: "
                    "tortoise_graph_overview(section='sources').",
        risk="destructive",
        http_policy=True,
        sdk_method="manage_source_trust",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_manage_source_trust(url: str,
                                 tier: str | None = None,
                                 assessor: str | None = None,
                                 score: float | None = None,
                                 rationale: str | None = None) -> dict:
    """Set how far a source is trusted — row 18. Dispatch is BY ARGUMENT.

    `tier=` sets the credibility tier (T0-T4). `score=` + `assessor=` +
    `rationale=` records an assessment (a reputation-weighted Statement Point).
    Supplying both is refused: they are different writes, not two spellings of
    one. Reads are `tortoise_graph_overview(section="sources")` — the tier is a
    property of the source, so reading it is not a trust write.

    Absorbs `tortoise_assess_source` and `tortoise_set_source_tier` (retired,
    still answering).
    """
    return _safe(_quota_gated(_get_org_sdk().manage_source_trust, "points",
                              truth_carried=True), url,
                 tier=tier, assessor=assessor, score=score, rationale=rationale)
