# Archived mcp-tool `tortoise_get` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get",
        id="surface.get",
        description="Fetch a node by id — consolidates get_point/get_entity/get_operator/"
                    "get_events/get_session/get_governance. type: point|operator|entity|"
                    "event|session|events|governance. Omitted type → auto-detect by id "
                    "lookup (id|eventId|url, then session_id/sessionId).",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches to legacy tools)
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get(id: str, type: str | None = None,
                 limit: int = 20) -> Any:
    """Fetch a node by id — consolidates get_point/get_entity/get_operator/
    get_events/get_session/get_governance (epic #888 W3, PR #912).

    type selects the node kind:
      point | operator | entity | event | session | events | governance
    Omitted type → auto-detect by id lookup (Point/Subject/Object/Source/Event
    by id|eventId|url; AgentSession by session_id|sessionId).

    Returns the node properties (same shape as the legacy tool it replaces).
    type='events': id is optional — recent Events list, id used as an
        eventKind filter when given (get_events(eventKind=id, limit=limit)).
    type='governance': entities joined to the Subject id by an ownedBy edge,
      each row carrying `direction` relative to it ("in" = declared, the Subject
      owns the row; "out" = the row owns the Subject — #14852).
    """
    if not isinstance(type, str) or not type.strip():
        if not isinstance(id, str) or not id.strip():
            return _SafeError(
                {"error": "get: 'id' is required when type is omitted"})
        return _get_auto_detect(id.strip())
    t = type.strip().lower()
    if t == "events":
        # get_events is a list surface — id is an optional eventKind filter
        return tortoise_get_events(eventKind=id or None, limit=limit)
    if not isinstance(id, str) or not id.strip():
        return _SafeError({"error": f"get: 'id' is required for type={t!r}"})
    id = id.strip()
    if t == "point":
        return tortoise_get_point(id)
    if t == "operator":
        return tortoise_get_operator(id)
    if t == "entity":
        return tortoise_get_entity(id)
    if t == "event":
        return tortoise_get_entity(id)  # Event nodes resolve via get_entity
    if t == "session":
        return _safe(_get_org_sdk()._get_session, id)
    if t == "governance":
        return tortoise_get_governance(id)
    return _SafeError({"error": f"get: unknown type {type!r}. "
                                f"Valid types: {', '.join(_GET_TYPES)}"})
