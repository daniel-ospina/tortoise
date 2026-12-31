# Archived mcp-tool `tortoise_mine_conversations` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_mine_conversations'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_mine_conversations",
        id="surface.mine_conversations",
        description="Mine agent conversations (single transcript or corpus "
                    "batch) into the graph — extraction, entity reification, "
                    "content dedup, temporal wiring, W-3 batch gate. Batch "
                    "per-file failures reported non-fatally in 'errors'. "
                    "WRITES to the graph; corpus mode walks the server "
                    "filesystem — stdio/CLI only (excluded from tenant HTTP).",
        risk="destructive",  # wraps ingest_corpus — the same corpus re-ingest
        http_policy=False,
        sdk_method="mine_corpus",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_mine_conversations(transcript: str | None = None,
                                corpus_dir: str | None = None,
                                source_id: str | None = None,
                                extract_entities: bool = True,
                                content_dedup: bool = True,
                                session_date: str | None = None,
                                participants: Any = None) -> dict:
    """Mine agent conversations into the graph (W-1..W-4, #787).

    Single transcript (transcript= + source_id=) or a batch corpus
    (corpus_dir= — per-file failures reported non-fatally in 'errors',
    mined-marker resume, R17 security validation). Returns the mine result
    incl. batch_id/batch_status (W-3 gate), dedup_* and temporal_* keys.
    """
    # Filesystem-walk vector (same as ingest_corpus/index_sessions): the
    # corpus path is caller-controlled and rglobs the HOST filesystem —
    # excluded from tenant HTTP; stdio/CLI only (#1090 review).
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    sdk = _get_org_sdk()
    if corpus_dir is not None:
        return _safe(sdk._mine_corpus, corpus_dir,
                     extract_entities=extract_entities)
    if not transcript or not source_id:
        return _SafeError({"error": "transcript= and source_id= are required "
                                    "(or corpus_dir= for a batch)"})
    try:
        from tortoise.api import EventAPI  # noqa: I001
        from tortoise.log import EventLog
        from tortoise.mining import mine_conversation
        import tempfile, os  # noqa: E401
        log = sdk._get_event_log()
        if log is None:
            # A SCRATCH buffer, never a journal: the miner appends to it and the
            # directory is referenced by nothing after this call, so a record
            # row filed from it can never be replayed or healed. `scratch()` is
            # the ONE place that marker is set, because the seam reads `durable`
            # off the log (#9231 review P1/P2) — the sdk returned None, i.e.
            # this lane is journal-less by design.
            log = EventLog.scratch(os.path.join(
                tempfile.mkdtemp(prefix="tortoise_mcp_mine_"), "events.jsonl"))
        api = EventAPI(log, initiated_by="extractor", agent_id="mcp",
                       projection=sdk._get_proj())
    except Exception as exc:
        # This `try` builds a `tempfile.mkdtemp()` path and opens an `EventLog`,
        # so an `OSError` here stringifies with an absolute server path.
        # `_scrub_error` removes hosts, NOT paths — so the fault is logged with
        # its traceback and the caller gets the curated refusal (#15356).
        _log.error("mine setup failed: %s", exc, exc_info=True)
        return _SafeError({
            "error": "mine setup failed - the miner could not be initialised; "
                     "the cause is in the server log"})
    if _ep.get_ep_write_hook() is not None:
        def mine(*args, **kwargs):
            return _governed_mcp_write(mine_conversation, "mine_conversation", args, kwargs)
    else:
        mine = mine_conversation
    return _safe(mine, transcript, source_id, api,
                 extract_entities=extract_entities,
                 content_dedup=content_dedup,
                 session_date=session_date,
                 participants=participants,
                 sdk=sdk)
