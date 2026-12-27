# Archived mcp-tool `tortoise_get_governance` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get_governance'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_governance",
        id="surface.get_governance",
        description="Get all entities joined to a Subject by an `ownedBy` edge, each row "
                    "carrying `direction` relative to that Subject (#14852): \"in\" = "
                    "the edge runs (entity)->(subject), the DECLARED orientation, so the "
                    "Subject owns it; \"out\" = the reverse, so the row owns the Subject.",
        risk="read",
        http_policy=True,
        sdk_method="_get_owned_entities",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_governance(subject_id: str) -> list[dict]:
    """Every entity joined to a Subject by an ownedBy edge, each with its direction.

    Alias → get(id, type='governance') (epic #888 W3). Each row carries
    `direction` relative to `subject_id` (#14852): "in" is the DECLARED
    orientation (entity --ownedBy--> subject, so the subject owns it); "out"
    is the reverse, so the row owns the subject. Both are returned — an empty
    list is a claim that nothing is governed here, and a one-sided read
    answered exactly that for a graph written in the old stored order.
    """
    return _safe(_get_org_sdk()._get_owned_entities, subject_id)
