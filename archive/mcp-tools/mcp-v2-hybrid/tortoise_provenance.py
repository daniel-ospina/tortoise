# Archived mcp-tool `tortoise_provenance` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_provenance'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_provenance",
        id="surface.provenance",
        description="Provenance chain — 'Who decided this?' "
                    "Follows authoredBy → Subject → delegation.",
        # ⛔ maintenance, NOT read (#12951 review, P1): the handler answers through
        # `check_confidence(claim_id, include_provenance=True)`, whose claim arm reaches
        # `get_confidence` — and that read's lazy-consistency path DREAMS a dirty root
        # (`dream(dirty_only=True, …)` SETs `n.confidence`), a graph write. The tier is
        # what produces `readOnlyHint`, so a `read` tier here advertised "this call
        # writes nothing" over a call that does — the exact #4122 defect this file's
        # `READ_THROUGH_WRITE_METHODS` ledger exists to refuse. `require_calibration=False`
        # is forwarded into that dream, so the write happens on the uncalibrated path too.
        # A `graphs:read` key can still call it: maintenance is the third state, for
        # exactly this shape — it just does not auto-approve. Same tier as
        # `tortoise_check_confidence` / `tortoise_get_confidence`, which reach the same
        # writer.
        risk="maintenance",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into check_confidence(claim_id, include_provenance=True); the handler answers through it
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_provenance(point_id: str) -> dict:
    """Provenance chain — "Who decided this?" Follows authoredBy → Subject → delegation."""
    return _safe(_check_confidence_provenance, point_id)
