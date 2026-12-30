# Archived mcp-tool `tortoise_file_human_approval` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_file_human_approval'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_file_human_approval",
        id="surface.file_human_approval",
        description="File a human approval of a planning artifact to the graph. "
                    "Creates Event (eventKind: humanApproval) + decision Point "
                    "(pointKind: humanApproval) + unidirectional IMPL fan-out "
                    "(label approvedBy) so dependent claims strengthen.",
        risk="write",
        http_policy=True,
        sdk_method="record_decision",  # #11609 lane B: retired into the container
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_file_human_approval(approver_id: str, artifact_id: str,
                                 point_ids: Any,
                                 decision_content: str | None = None) -> dict:
    """File a human approval of a planning artifact to the graph (#531).

    Records an Event (eventKind: humanApproval) with full provenance
    (approver, artifact, approved claims), carries the EP evidence prior on that
    Event, and fans out unidirectional IMPL edges (label approvedBy) from it to
    the approved claim Points so dependent claims strengthen. ⛔ No decision
    Point is created any more (#15147 S7: a decision IS an Event), so
    `decision_point_id` in the reply is always null.

    approver_id: Subject id of the human approving
    artifact_id: Object id, or the url of the document Source, of the artifact
        being approved
    point_ids: claim Point ids being approved
    decision_content: optional content override for the approval record

    Returns {event_id, decision_point_id, impl_operator_ids, confidence_delta}.
    """
    point_ids = _parse(point_ids)
    return _safe(_quota_gated(_get_org_sdk().record_decision, "points",
                              abuse_weight=1, truth_carried=True),
                 approver_id, artifact_id, point_ids, decision_content)
