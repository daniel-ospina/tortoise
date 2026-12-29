# Archived mcp-tool `tortoise_approve_merge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_approve_merge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_approve_merge",
        id="surface.approve_merge",
        description="Review a dedup/temporal candidate — action=merge|reject. "
                    # ⛔ #15708: this text is COMPRESSED, not extended — a CHANGED
                    # description is not an incumbent (cap 300, #15147), so the
                    # target_id clause cost words instead of gaining them.
                    "Optional target_id (#15708) picks a user-forced merge's "
                    "survivor and keeps the merged-away name as a searchable "
                    "alias. Wiring deferred for live priors. WRITES review "
                    "flags + wires edges. Not idempotent for DEDUP: a repeat "
                    "re-records its event.",
        risk="write",
        # ⛔ NOT idempotent for every branch (#10849 review). The TEMPORAL branch
        # guards a re-approval ("re-approving with the SAME action is a no-op —
        # no duplicate event"), but the DEDUP branch does not: after its
        # already-linked check it falls through unconditionally to
        # `_emit_event("DedupeRecorded"|"DedupeRejected", …)`, which writes a
        # journal line AND a graph event record — so a retry is visible twice to
        # `poll_events`. The two branches disagree; the flag is the half that is
        # wrong, and a repeat is not safe until the guard matches.
        http_policy=True,
        sdk_method="approve_merge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_approve_merge(candidate_id: str,
                           action: str = "merge",
                           target_id: str | None = None) -> dict:
    """Review a dedup/temporal candidate (W-2/W-4, #787).

    action='merge' → content: wire the alreadyDecided IMPL (draft prior) or
    defer to promotion (live prior); temporal: defer the NAND/supersede to
    promotion. action='reject' → the candidate stays separate and is no
    longer surfaced.

    ``target_id`` (#15708) names the survivor explicitly — a USER-FORCED merge.
    The merged-away name/content is preserved as a searchable alias on the
    survivor (entities: ``aliases[]``; Points: ``aliases[]`` + ``_aliasText``).
    Valid only with ``action='merge'``. Additive: no new tool, no new method.

    ⛔ NOT idempotent for every branch: the temporal branch guards a repeat of the
    same action, but the dedup branch emits its DedupeRecorded/DedupeRejected
    event unconditionally after the already-linked check — so a retry is visible
    twice to poll_events.
    """

    return _safe(_get_org_sdk().approve_merge, candidate_id, action=action,
                 target_id=target_id)
