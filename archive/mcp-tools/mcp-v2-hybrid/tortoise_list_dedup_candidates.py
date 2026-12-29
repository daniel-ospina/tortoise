# Archived mcp-tool `tortoise_list_dedup_candidates` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_list_dedup_candidates'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_list_dedup_candidates",
        id="surface.list_dedup_candidates",
        description="Review queue for dedup/temporal candidates "
                    "(candidate_type=content|temporal|entity). Returns an object "
                    "envelope whose `result` key holds the rows — see the "
                    "wrapper's note (#12364).",
        risk="read",
        http_policy=True,
        sdk_method="",  # #11609: the SDK method retired into review_link_candidates(kind=\'dedup\'); the handler answers through it
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_list_dedup_candidates(candidate_type: str = "content",
                                   limit: int = 50) -> dict:
    """Review queue for dedup/temporal candidates (W-2/W-4, #787).

    candidate_type='content' → content-dedup candidates; 'temporal' →
    contradictory/replacement decision Points pending promotion wiring;
    'entity' → real entity-duplicate PAIRS from the exact → fuzzy → semantic
    chain (#12047), or a raised error when the scan cannot run — never an empty
    list standing in for "cannot answer". Each entry carries
    {id, content, pointKind, method/similarity (content) or replacement
    (temporal), target_id, candidate_type, status}; an entity row names the pair
    as candidate_id/existing_id with the method and similarity that proposed it.

    ⛔ The queue comes back INSIDE ``{"result": [...]}``, and the annotation
    stays ``-> dict``, because `TortoiseSDK.list_dedup_candidates` returns a LIST
    on every branch while FastMCP derives the `output_schema` from this
    annotation (#12364 class; found by the AREA B sweep in #11081). An
    annotation that disagreed with the value made FastMCP refuse its own
    result — EVERY call failed with "structured_content must be a dict or
    None", including on an empty queue, which is what proves it is type-level
    and not data-dependent. Enveloping the rows keeps the served declaration
    byte-identical (no owner approval owed) and gives the client one shape.
    """
    rows = _safe(_get_org_sdk().review_link_candidates, "dedup",
                 candidate_type=candidate_type, limit=limit)
    if isinstance(rows, _SafeError):
        return rows  # the failure channel stays _safe's, never an envelope
    return {"result": rows}
