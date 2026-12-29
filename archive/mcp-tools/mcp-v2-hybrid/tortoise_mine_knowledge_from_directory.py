# Archived mcp-tool `tortoise_mine_knowledge_from_directory` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_mine_knowledge_from_directory'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_mine_knowledge_from_directory",
        id="surface.mine_knowledge_from_directory",
        description="Mine a FOLDER of files, each by its own content type (#4282 row "
                    "17) — the batch form of tortoise_ingest_knowledge, not a "
                    "kind of indexing: this call EXTRACTS, "
                    "tortoise_index_sources_from_directory does not. It absorbs the "
                    "retired conversations-mining door. EXCLUDED from tenant HTTP — walks the "
                    "server filesystem.",
        risk="destructive",
        http_policy=False,
        sdk_method="mine_knowledge_from_directory",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_mine_knowledge_from_directory(directory: str,
                                           extract_entities: bool = True) -> dict:
    """Mine a FOLDER of files — row 17. Each file is mined by its own type.

    Absorbs `tortoise_mine_conversations` (retired, still answering). It is the
    BATCH FORM of `tortoise_mine_knowledge_from_session`, not an indexing mode:
    this call extracts, `tortoise_index_sources_from_directory` does not.

    #329: EXCLUDED from tenant HTTP — walks the server filesystem. Stdio/CLI only.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory of conversation files."})
    return _safe(_quota_gated(_get_org_sdk().mine_knowledge_from_directory, "points"),
                 directory, extract_entities=extract_entities)
