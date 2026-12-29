# Archived mcp-tool `tortoise_dream_health` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_dream_health'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_dream_health",
        id="surface.dream_health",
        description="Dream observability (epic 903-C7): zero-output "
                    "silent-death alarm verdict + health record (last pass, "
                    "coverage, failure rate, region_attempts, warm-start "
                    "savings). Embedded call-triggered evaluator.",
        risk="read",
        http_policy=False,
        sdk_method="_dream_health_check",
        rest_spec=RestSpec(method="GET", path="/v1/dream/health"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_dream_health() -> dict:
    """Dream observability (epic 903-C7, #1245): the zero-output silent-death
    alarm verdict + health record (last pass, coverage, failure rate,
    region_attempts, warm-start savings). Embedded call-triggered evaluator
    (no daemon per #176)."""
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    return _safe(_get_org_sdk()._dream_health_check)
