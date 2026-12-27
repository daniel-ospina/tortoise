# Archived mcp-tool `tortoise_mine_knowledge_from_session` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_mine_knowledge_from_session'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_mine_knowledge_from_session",
        id="surface.mine_knowledge_from_session",
        description="Retired forward into tortoise_ingest_knowledge (#15761, row 16). "
                    "Pass `conversation=` (session turns; CONSENT #8547: needs "
                    "`X-Tortoise-Capture: 1` from client config — tell the user before "
                    "you call) or `items=` (distilled batch).",
        risk="destructive",
        http_policy=True,
        sdk_method="ingest_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_mine_knowledge_from_session(conversation: Any = None,
                                         session_id: str | None = None,
                                         harness: str | None = None,
                                         machine_id: str | None = None,
                                         model: str | None = None,
                                         source_id: str | None = None,
                                         extract_entities: bool = True,
                                         content_dedup: bool = True,
                                         session_date: str | None = None,
                                         participants: Any = None,
                                         items: Any = None,
                                         agent_name: str = "checkpoint",
                                         threshold: float = 0.95) -> dict:
    """Retired forward into `tortoise_ingest_knowledge` (#15761 / #3883).

    Delegates directly to `tortoise_ingest_knowledge` so existing callers keep
    working identically while `_RetiredToolTransform` surfaces the migration
    warning pointing to `tortoise_ingest_knowledge`.
    """
    return tortoise_ingest_knowledge(
        conversation=conversation,
        session_id=session_id,
        harness=harness,
        machine_id=machine_id,
        model=model,
        source_id=source_id,
        extract_entities=extract_entities,
        content_dedup=content_dedup,
        session_date=session_date,
        participants=participants,
        items=items,
        agent_name=agent_name,
        threshold=threshold,
    )
