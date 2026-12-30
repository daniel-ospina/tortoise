# Archived mcp-tool `tortoise_create_subject` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_subject'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_subject",
        id="surface.create_subject",
        description=(
            "Create a Subject node (team, role, organization, person), unless the "
            "kind names the other entity layer: the KIND decides the LABEL "
            "(#9964), so a kind the classifier partitions as an Object (e.g. "
            "subjectKind='core:skill') writes an :Object and is reported as "
            "advisories.kind_layer_routed."),
        risk="destructive",  # a repeat call re-applies caller props ON MATCH (#9572)
        http_policy=True,
        sdk_method="_create_subject",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_subject(name: str, subjectKind: str, props: Any = None) -> dict:
    """Create a Subject node (org, role, organization, person)."""
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk()._create_subject, "points",
                              truth_carried=True), name, subjectKind, **(props or {}))
