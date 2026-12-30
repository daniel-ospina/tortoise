# Archived mcp-tool `tortoise_poll_events` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_poll_events'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_poll_events",
        id="surface.poll_events",
        description="Poll graph/claim events after an opaque cursor (at-least-once). "
                    "Returns {events, next_cursor}. Event types: 12 registered claim "
                    "types (PointAdded, OperatorAdded, PointRetracted, PointSuperseded, "
                    "OperatorAnnotated, PointPromoted, OperatorPromoted, DedupeRecorded, "
                    "DedupeRejected, ObjectSuperseded, PointInvalidated, PointRevised). "
                    "PointRevised reaches the store, and the response adds `changes` "
                    "(per-claim before→after deltas), only while TORTOISE_CHANGE_FEED "
                    "is enabled.",
        # ⚠️ `read` IS DELIBERATE, AND IT IS A RECORDED CARVE-OUT (#9576, the
        # #4122 defect class). The handler path also runs interval-gated retention
        # housekeeping on SYSTEM-owned rows (`poll_events` -> `_maybe_purge_events`
        # -> `event_store.purge_expired`/`purge_overflow`, a `DETACH DELETE` of
        # expired-or-over-cap `:GraphEvent` rows, then `_refresh_first_seq` SETs the
        # `(:GraphEventMeta).first_seq` watermark), so a read-only key CAN cause a
        # DELETE and a watermark write. It stays `risk="read"` because both
        # alternatives are worse for the caller: `risk="write"` would take a poll
        # away from `graphs:read` keys entirely, and any non-read tier
        # (`maintenance` included) derives `readOnlyHint: false`, i.e. a
        # confirmation prompt in front of a tool agents poll in a loop. The rows are
        # the store's own bookkeeping, deleted by policy and never replayed by a
        # rebuild —
        # `docs/retention-and-deletion.md` records the window as an OPERATIONAL
        # property, not user content.
        #
        #   OVERRIDES: `risk="read"` ⇒ `readOnlyHint: true` ⇒ the call changes
        #   nothing the caller owns — this poll purges `:GraphEvent` rows the store
        #   owns, on a timer, idempotently. (#4122's tier axis was written for a
        #   DERIVED-value write; this is system-owned RETENTION, and #9576 is the
        #   ruling that it stays `read` rather than `maintenance`.)
        #
        # The decision is checkable, not just written down: the carve-out is
        # declared in `tests/tool_surface_capabilities.py` -> RETENTION_CARVEOUTS
        # (with the out-of-boundary mutation it covers), and a guard fails if this
        # entry moves to a WRITING tier (the carve-out then no longer covers a read),
        # if it stops reaching the purge, or if ANY other reading-tier
        # (`read | maintenance`) tool reaches one of those DECLARED mutations
        # without a carve-out. A new cross-module mutation is not auto-detectable
        # (that is the #9576 gap), so it must be added to `OUT_OF_BOUNDARY_MUTATORS`
        # alongside the code that introduces it.
        # Re-tier it deliberately or not at all: a move to a WRITING tier must
        # delete the carve-out with it, while a move to `maintenance` KEEPS it
        # (that tier must still declare the deletion, and the ledger has a green
        # state for both reading tiers). Either re-tier reds the ruling pin,
        # `test_the_read_classification_this_issue_asked_about`, which names
        # #9576/#4122 — see the `TestReadTierCannotHideAnOutOfBoundaryWrite`
        # family in `tests/test_tool_registry.py`.
        risk="read",
        http_policy=True,
        sdk_method="poll_events",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_poll_events(after: str | None = None, types: Any = None,
                         limit: int = 100) -> dict:
    """Poll graph/claim events after an opaque cursor (at-least-once).

    Returns {events: [...], next_cursor}. after=None → tail (oldest retained).
    Expired cursor → structured error ('cursor expired — replay from tail');
    malformed cursor → 'invalid cursor'. types: comma-free list of event types
    (12 registered claim types: PointAdded, OperatorAdded, PointRetracted,
    PointSuperseded, OperatorAnnotated, PointPromoted, OperatorPromoted,
    DedupeRecorded, DedupeRejected, ObjectSuperseded, PointInvalidated,
    PointRevised) or None for all. `PointRevised` rows exist, and the response
    additionally carries `changes` (per-claim before→after deltas, #2353), only
    while `TORTOISE_CHANGE_FEED` is enabled.

    readOnlyHint covers user-visible state: the poll NEVER mutates user
    content. A rare maintenance purge (retention) may run at most once per
    TORTOISE_EVENT_RETENTION_INTERVAL — an internal housekeeping DELETE of
    expired :GraphEvent nodes, gated so steady-state polls are read-only.
    """
    if types is not None:
        types = _parse(types)
        if not isinstance(types, list):
            types = [types]
    return _safe(_get_org_sdk().poll_events, after=after, types=types, limit=limit)
