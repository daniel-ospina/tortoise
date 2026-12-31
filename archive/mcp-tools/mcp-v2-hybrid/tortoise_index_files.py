# Archived mcp-tool `tortoise_index_files` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_index_files'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_index_files",
        id="surface.index_files",
        description="Index a corpus directory of .md files as Sources + Events "
                    "(D10: a document is a Source) (the unified index path — replaces "
                    "tortoise_index_sessions + tortoise_ingest_corpus file semantics "
                    "for local corpora). Returns the honest summary (file_count, "
                    "indexed, updated, skipped, failed, aborted, ignored, errors[], "
                    "by_kind). Idempotent — re-runs converge to skipped. On a shared "
                    "graph, give each corpus a unique corpus_name (default = directory "
                    "basename) to avoid cross-corpus url collisions. "
                    "EXCLUDED from tenant HTTP — walks server filesystem with user-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="index_directory",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_index_files(directory: str, corpus_name: str | None = None,
                        extract_metadata: bool = False) -> dict:
    """Index a corpus directory of .md files as Sources + Events (D10: a document
    is a Source; the unified index path, epic #900). Returns the honest §3.1 summary
    (file_count, indexed, updated, skipped, failed, aborted, ignored,
    errors[], by_kind). Idempotent: re-runs converge to skipped. On a shared
    graph, give each corpus a unique corpus_name (default = directory
    basename) to avoid cross-corpus url collisions.

    #329: EXCLUDED from tenant HTTP — walks server filesystem with a
    user-supplied path (path-traversal vector, same as index_sessions /
    ingest_corpus). Stdio-only. Node/edge-creating → quota-gated.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory containing .md files."})
    return _safe(_quota_gated(_get_org_sdk()._index_directory, "points"),
                 directory, corpus_name=corpus_name,
                 extract_metadata=extract_metadata)
