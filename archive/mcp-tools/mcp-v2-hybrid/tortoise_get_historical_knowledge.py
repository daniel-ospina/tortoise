# Archived mcp-tool `tortoise_get_historical_knowledge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get_historical_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_historical_knowledge",
        id="surface.get_historical_knowledge",
        description="Point-in-time read: what was true at `at_date`. Walks the CORRECTS "
                    "chain from `point_id` (a current or superseded Point) to the "
                    "point whose [validFrom, validTo] window covers the date. "
                    "EVERY reply carries `status` (found | ambiguous | absent) and "
                    "`found`; branch on `status`, never on `found` alone — "
                    "`ambiguous` carries `found: true` with two or more "
                    "`candidates` and NO `valid_point`. A `found` reply carries "
                    "`valid_point` plus `current` (the chain head) and `chain`.",
        risk="read",
        http_policy=True,
        sdk_method="get_historical_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_historical_knowledge(point_id: str, at_date: str) -> dict:
    """Point-in-time read: what was true at `at_date` (#11609 lane P7, target row 5).

    Walks the CORRECTS chain from `point_id` — a current OR a superseded Point —
    to the point whose ``[validFrom, validTo]`` window covers ``at_date``. Every
    supersede/invalidate written by this SDK stamps contiguous windows
    (``old.validTo == successor.validFrom``), so the walk answers "what was true
    then" exactly. The three-state answer is the contract: ``status`` is
    ``found`` | ``ambiguous`` | ``absent`` and **the caller must branch on
    ``status``, never on ``found`` alone** — ``ambiguous`` carries ``found: true``
    with two or more ``candidates`` and NO ``valid_point``, so reading ``found``
    as "one claim was true" would silently pick nothing from two.

    The body is the SDK method and nothing else: no door existed for this and no
    shaping is added here, because the SDK's own docstring is the contract for
    the reply (including the inclusive-at-both-ends coverage rule that makes a
    shared chain boundary report ``ambiguous`` — an OPEN decision, ONTOLOGY §4.7).
    """
    return _safe(_get_org_sdk().get_historical_knowledge, point_id, at_date)
