# Archived mcp-tool `tortoise_promote_point` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_promote_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_promote_point",
        id="surface.promote_point",
        description="Reviewer-gated draft→live promotion — the only path a "
                    "draft extraction Point may go live (quarantine lock, "
                    "R16 operator promotion, deferred dedup/temporal wiring). "
                    "WRITES status + wires edges.",
        risk="destructive",
        http_policy=True,
        sdk_method="_promote_point",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_promote_point(point_id: str) -> dict:
    """Reviewer-gated draft→live promotion (Phase-4, #785/#787).

    The ONLY path a draft extraction Point may go live: blocks on
    quarantined batches {blocked, reason, batch_id}, rejects operator
    nodes, no-ops on already-live (DE2E-N9), promotes incident draft
    operators once all endpoints are live (R16), and wires deferred
    dedup/temporal links (Variant C / W-4).
    """
    return _safe(_get_org_sdk()._promote_point, point_id)
