# Archived mcp-tool `tortoise_get_source_reliability` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get_source_reliability'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_source_reliability",
        id="surface.get_source_reliability",
        description="Derive a Source's reliability (0-1) — query-time, "
                    "cache-consistency-checked. NOTE: refreshes the reliability "
                    "cache on the Source node (write-through projection), so not read-only.",
        risk="write",
        # ⛔ NOT idempotent, and an earlier revision of this PR declared it so
        # (#10849 review). The reasoning was "a repeat converges on the same
        # value" — but the value is CLOCK-dependent: `mean = alpha / (alpha +
        # beta)` over `_compute_source_prior` → `aggregate_prior(recency_decay=…)`,
        # whose `now` defaults to the wall clock, so a repeat past the cache
        # interval re-derives and re-STORES a different float (measured 0.65087406
        # → 0.65087345 at +1 h → 0.65043060 at +30 d). That is the same property
        # this file already uses to keep the `maintenance` tier non-idempotent —
        # `tortoise_compute_confidence`'s own note is "call 2 starts from the value
        # call 1 stored (0.693315 -> 0.693320), so repeated calls DO have an
        # additional effect". So the `write` tier default stands: a repeat is a
        # real write.
        idempotent=False,
        http_policy=True,
        sdk_method="_get_source_reliability",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_source_reliability(url: str) -> dict:
    """Derive a Source's reliability (0-1) — query-time, cache-consistency-checked.

    Reliability is the mean of the same modulated prior EP uses as base weight
    (tier + recency decay + reputation-weighted agent assessments). Untiered +
    unassessed → None. NOTE: refreshes the documented reliability cache on the
    Source node (write-through projection), so this tool is not read-only.
    """
    return _safe(_get_org_sdk()._get_source_reliability, url)
