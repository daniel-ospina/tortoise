# Archived mcp-tool `tortoise_index_sources_from_directory` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_index_sources_from_directory'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_index_sources_from_directory",
        id="surface.index_sources_from_directory",
        description="Register a directory's files as sources — NOTHING is extracted "
                    "(#4282 row 15). The three older per-kind indexing doors "
                    "redirect here: `file_type='agent_session'` files a session "
                    "transcript and `file_type='doc'` a document corpus. "
                    "`extract_metadata` defaults PER ARM to the absorbed door's own "
                    "value (`true` for `agent_session` only) "
                    "and `llm_model` is forwarded on the arms that had it. "
                    "`file_type`: auto | "
                    "agent_session | meeting | doc. Batched and resumable "
                    "(progress_file). Returns the honest summary (file_count, indexed, "
                    "updated, skipped, failed, aborted, ignored, errors[], by_kind); "
                    "idempotent — re-runs converge to skipped. On a shared graph, give "
                    "each corpus a unique corpus_name (default = directory basename) to "
                    "avoid cross-corpus url collisions. EXCLUDED from tenant HTTP — "
                    "walks the server filesystem with a caller-supplied path.",
        risk="destructive",
        http_policy=False,
        sdk_method="index_sources_from_directory",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_index_sources_from_directory(directory: str,
                                          file_type: str = "auto",
                                          corpus_name: str | None = None,
                                          extract_metadata: bool | None = None,
                                          llm_model: str | None = None,
                                          progress_file: str | None = None) -> dict:
    """Register a directory's files as sources — row 15. **Nothing is extracted.**

    `file_type` is the discriminator: `auto` (detect per file) | `agent_session`
    | `meeting` | `doc`. Batched and resumable (`progress_file`). Absorbs
    `tortoise_index_files` (retired, still answering) and the two tools already
    retired into it — `tortoise_index_sessions` (`file_type="agent_session"`) and
    `tortoise_ingest_corpus` (`file_type="doc"`).

    ⛔ The absorbed doors did NOT share one default for `extract_metadata`, and
    collapsing them onto one would silently change what a migrating caller gets
    (#12948 review P2-3): `tortoise_index_sessions` extracted metadata by DEFAULT
    (and took `llm_model`), while `tortoise_index_files` / `tortoise_ingest_corpus`
    did not. So the default is resolved PER ARM — `None` means "the absorbed door's
    own default": `True` for `agent_session` (the one arm a door defaulted ON),
    `False` for every other arm including `meeting`, where no retired door ever
    extracted by default. `llm_model` is forwarded on the arms that had it. Pass an
    explicit value to override either.

    #329: EXCLUDED from tenant HTTP — walks the server filesystem with a
    caller-supplied path. Stdio/CLI only; node-creating, so quota-gated.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if not os.path.isdir(directory):
        return _SafeError({"error": f"Directory not found: {directory!r}. Provide a valid "
                                    f"path to a directory containing .md files."})
    # `tortoise_index_sessions`' own default (metadata extraction ON) applies to
    # the session-shaped arm it absorbed. `meeting` does NOT get it: no retired
    # door ever defaulted extraction ON for meetings, so flipping it there would
    # be this container inventing a default and calling it parity.
    metadata_arm = file_type == "agent_session"
    if extract_metadata is None:
        extract_metadata = metadata_arm
    # `tortoise_index_sessions` always FORWARDED `llm_model` (None when the caller
    # did not set it); the corpus doors passed no model at all and so took the
    # SDK's default. Mirroring that keeps each arm's behaviour, not just its flag.
    extra: dict[str, Any] = {}
    if llm_model is not None or metadata_arm:
        extra["llm_model"] = llm_model
    return _safe(_quota_gated(_get_org_sdk().index_sources_from_directory, "points"),
                 directory, file_type=file_type, corpus_name=corpus_name,
                 extract_metadata=extract_metadata, progress_file=progress_file,
                 **extra)
