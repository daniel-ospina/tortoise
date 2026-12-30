# Archived mcp-tool `tortoise_register_source` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_register_source'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_register_source",
        id="surface.register_source",
        description="Declare a source exists — the URL is its identity (#4282 row 14). "
                    "The one declaring door: the retired per-kind entry points "
                    "redirect here. `tier` (T0-T4) overrides the tier "
                    "the source KIND derives; `sourceDate` is the evidence-age clock. "
                    "An existing Source (URL collision) is never re-kinded.",
        risk="write",
        idempotent=True,
        http_policy=True,
        sdk_method="register_source",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_register_source(url: str, sourceKind: str, tier: str | None = None,
                             sourceDate: str | None = None, props: Any = None) -> dict:
    """Declare a source exists — row 14.

    ⛔ **The `url` is NOT its identity since #15702 slice 2** — the source gets
    an immutable canonical `id` (`src_…`, returned in the result) and `url` is
    the lookup property. The `url` COLLISION rule below is unchanged: a second
    call naming the same identity (by any of its spellings) merges the one node.

    Absorbs `tortoise_create_source` (retired, still answering). `tier` (T0-T4)
    overrides the tier the source KIND would derive; `sourceDate` is the
    evidence-age clock. A URL collision never re-kinds the existing Source.
    """
    props = _parse(props) or {}
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    # tier/sourceDate are first-class kwargs (#398) — pop from props if a legacy
    # caller passed them there (kwarg wins; avoids TypeError on splat).
    props.pop("tier", None)
    props.pop("sourceDate", None)
    return _safe(_quota_gated(_get_org_sdk().register_source, "points",
                              truth_carried=True), url, sourceKind,
                 tier=tier, sourceDate=sourceDate, **props)
