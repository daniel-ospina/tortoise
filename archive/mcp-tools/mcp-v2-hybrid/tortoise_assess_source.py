# Archived mcp-tool `tortoise_assess_source` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_assess_source'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_assess_source",
        id="surface.assess_source",
        description="Record an agent's assessment of a Source (0-1 score + rationale). "
                    "Creates a pointKind='assessment' Statement Point; latest per "
                    "(url, assessor) wins; weighted by assessor reputation.",
        risk="destructive",
        http_policy=True,
        sdk_method="assess_source",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_assess_source(url: str, assessor: str, score: float,
                           rationale: str) -> dict:
    """Record an agent's assessment of a Source (0-1 score + rationale).

    Creates a pointKind='assessment' Statement Point (ontology §2 — evaluations
    are Points, not edges). Latest assessment per (url, assessor) wins; older
    are marked outdated. Weighted by the assessor's reputation snapshot
    (compute_reputation at write time). Feeds the source's reliability factor
    (clamped [0.1, 2.0]).
    """
    # ⛔ #13829 — TRUTH-CARRIED: `_assess_source` creates exactly ONE Point per
    # call, through `TortoiseSDK._create_point` (`sdk.py:62409`) — the door's ONE
    # write, and therefore the ONE consumer of the verdict this declaration
    # publishes. The `outdated` sweep that follows has NO consumer at all (#14891
    # review rounds 6-7): it marks the older rows with a raw projection
    # `SET p.outdated = true` (`sdk.py:62429`) plus `_emit_event`/`_mark_dirty`/
    # `_invalidate_*`, never `_update_point` — which DOES consume a published
    # verdict at its top (`sdk.py:23495`, #13835). ⛔ So "update" is not a synonym
    # for "no consumer", and "the sweep would spend the verdict" is not a reason
    # either: one write, one consumer, both inside `_create_point`, which is what
    # the declaration rests on.
    # One write, one consumer.
    return _safe(_quota_gated(_get_org_sdk()._assess_source, "points",
                              truth_carried=True),
                 url, assessor, score, rationale)
