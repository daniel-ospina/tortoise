# Archived mcp-tool `tortoise_belief_timeline` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_belief_timeline'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_belief_timeline",
        id="surface.belief_timeline",
        # #15147 S7 — the POPULATION changed, so the text does: a decision is an
        # :Event now, and the read serves concluded decision Events rather than
        # Decision Points. Retired into `check_confidence(topic=...)` (#11609
        # Phase 2), so this is the shim's description — still the string a caller of
        # the retired name reads, which is why it is corrected rather than frozen.
        description="The dated chain of decisions about a topic, oldest first. "
                    "Use to see how a topic's decisions evolved and which "
                    "superseded which. Serves concluded decisions; for one "
                    "claim's confidence, use `tortoise_check_confidence`.",
        risk="read",
        http_policy=True,
        sdk_method="_belief_timeline",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_belief_timeline(topic: str, limit: int = 50) -> dict:
    """Dated, ordered chain of DECISIONS about a topic (J-4, #786/#787).

    Concluded decision Events (`eventKind: decision`, `endedAt` set and at least
    one `selectedIn` edge) aboutObject-connected to the topic entity, oldest first,
    each with {decision_id, content, eventKind, endedAt, status, selected}. Since
    #15147 S7 the population is decision EVENTS, not Decision Points — a decision is
    an Event now, so a Point-shaped read silently stopped matching new decisions.
    `selected` is a list, because a decision may choose more than one option
    (#15195 retired the single-valued `outcome`).
    `status` lets a concluded-then-replaced decision read as replaced, which is
    how "which superseded which" is answered; a decision that ended WITHOUT a
    selection (called off, or replaced before concluding) did not conclude and is
    not in the chain. `limit` is a newest-end window.

    ⛔ The rows are returned INSIDE ``{"result": [...]}``, and the annotation
    stays ``-> dict``, because `TortoiseSDK.belief_timeline` returns a LIST
    while this wrapper must advertise a shape FastMCP will accept (#12364).
    FastMCP derives the tool's `output_schema` from the wrapper's annotation,
    so an annotation that disagreed with the value made FastMCP refuse its own
    result: every call failed with "structured_content must be a dict or None",
    and `_safe()` could not intercept it because the refusal happens after the
    SDK call returns. Enveloping the rows keeps the served declaration
    byte-identical (no owner approval owed) and gives the client one shape.
    Pinned by `tests/test_12364_mcp_list_return_annotations.py`.
    """
    rows = _safe(_get_org_sdk()._belief_timeline, topic, limit=limit)
    if isinstance(rows, _SafeError):
        return rows  # the failure channel stays _safe's, never an envelope
    return {"result": rows}
