# Archived mcp-tool `tortoise_get_confidence` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get_confidence'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_confidence",
        id="surface.get_confidence",
        description="Get EP confidence for a claim: {mean, variance, alpha, beta}.",
        risk="maintenance",
        # same lazy refresh path as compute_confidence: a repeat call can store a
        # re-derived score, so it is NOT a no-op (#4122 review)
        idempotent=False,
        http_policy=True,
        sdk_method="_get_confidence",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_confidence(claim_id: str,
                            require_calibration: bool | None = None) -> dict:
    """Get EP confidence for a claim: {mean, variance, alpha, beta}.

    #1157: the (possibly writing) lazy-dream read is gated on calibration
    state like the other EP surfaces — CalibrationError when evidence points
    are uncalibrated. None (default) resolves to the shared fail-closed
    posture TORTOISE_EP_REQUIRE_CALIBRATION (default True, post-#344); pass
    False explicitly to opt out.
    """
    return _safe(_get_org_sdk()._get_confidence, claim_id,
                 require_calibration=require_calibration)
