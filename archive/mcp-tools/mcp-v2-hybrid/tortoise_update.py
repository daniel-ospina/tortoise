# Archived mcp-tool `tortoise_update` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_update'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_update",
        id="surface.update",
        description="Update a Point OR entity by id. Points get point-lifecycle semantics "
                    "(draft→live promote via status — an already-live point is an idempotent "
                    "no-op, version increment for Point:Object, status validation); entities "
                    "get a plain property update.",
        risk="destructive",
        http_policy=True,
        # #12915 review F1: this door routes through `sdk.update_knowledge` (the
        # relay `_update_entity_any`, which the absorbed `tortoise_update_point` /
        # `tortoise_update_entity` handlers already call), NOT `sdk.update` —
        # `update` sends a Point to `update_point`, which journals no `restatus`
        # record and refuses every non-promote transition by a fixed sentence.
        # This door is what `tortoise_update_knowledge`'s `props` arm delegates to,
        # so the container and the doors it absorbs cannot disagree about behaviour.
        sdk_method="update_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_update(id: str, props: Any = None) -> dict:
    """Update a Point OR entity by id. Points get point-lifecycle semantics
    (draft→live promote via status — an already-live point is an idempotent
    no-op, version increment for Point:Object, status validation, a journalled
    `restatus` for a status write, and a named refusal for an undeclared
    transition); entities get a plain property update.

    ⛔ Route is `sdk.update_knowledge`, **not** `sdk.update` (#12915 review F1).
    This door is the one `tortoise_update_knowledge`'s `props` arm delegates to,
    and `sdk.update` sends a Point to `update_point`, which (a) appends NO
    journal record for a status write — the `derived = replay(journal)` class,
    so a rebuild loses the transition — and (b) refuses every non-promote
    transition with one fixed sentence that names neither the target status nor
    the transition. `update_knowledge`'s property arm is the same RELAY the
    absorbed `tortoise_update_point` / `tortoise_update_entity` handlers below
    already call (`_update_entity_any` → `_update_entity`), so all four doors
    land on one writer and cannot disagree about behaviour.
    """
    props = _parse(props)
    _reject = _reject_server_managed_props(props)
    if _reject:
        return _SafeError({"error": _reject, "code": ERR_INVALID})
    return _safe(_quota_gated(_get_org_sdk().update_knowledge, "points",
                              truth_carried=True),
                 id, **(props or {}))
