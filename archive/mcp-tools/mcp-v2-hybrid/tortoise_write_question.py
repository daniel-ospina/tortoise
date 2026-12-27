# Archived mcp-tool `tortoise_write_question` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_write_question'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_write_question",
        id="surface.write_question",
        # #15147 S6 — options are ENTITIES now and the decision is an Event, so the
        # text that taught `option`/`evidence` Points is replaced (≤300 chars: the
        # AX cap, `tests/test_tool_registry.py::TestDescriptionCap`).
        description="File a question with the options it weighs, the evidence, and "
                    "the outcome. Use for a low-stakes decision whose answer is "
                    "clear: one call records the menu, the evidence and what was "
                    "chosen. Pass `option_entities` when the options already "
                    "exist; omit it and one work item is created per option.",
        risk="write",
        http_policy=True,
        sdk_method="write_question",
    ),
# ── verbatim from tortoise/mcp_server.py ──

def tortoise_write_question(options: Any, evidence: Any, choice: int,
                            option_entities: Any = None) -> dict:
    """File a QUESTION with its options and the evidence behind them (#4282 row 20).

    Was `tortoise_file_decision` — it was filing a *question* and calling it a
    decision (`beta-sdk-surface.md`). The body is that handler, and since #15147
    S6 it writes the decision MODEL rather than the retired one: the decision is
    an `:Event {eventKind: decision}` concluded at the chosen option, each option
    is an ENTITY joined by a `consideredIn` participation edge (one draft
    `WorkItem` per description, or the existing ids in `option_entities`), and the
    evidence statements are `statement` Points IMPL'd to the CHOSEN OPTION —
    reasons never hang off the decision (`ONTOLOGY.md` §2). No `pointKind: option`
    is written.

    Returns {decision_id, outcome, option_ids, evidence_ids}.
    """
    if option_entities is None:
        return tortoise_file_decision(options, evidence, choice)
    return tortoise_file_decision(options, evidence, choice,
                                  option_entities=option_entities)
