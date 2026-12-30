# Archived mcp-tool `tortoise_find_cross_lens_candidates` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_find_cross_lens_candidates'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_find_cross_lens_candidates",
        id="surface.find_cross_lens_candidates",
        description="Cross-lens candidate discovery (READ-ONLY, #438 bring-your-own-agent): "
                    "surface unverified candidate pairs between Points from DIFFERENT "
                    "sources (cross-stream discovery over the vector index) with lens "
                    "pair, cosine similarity, point context, and dedup vs existing "
                    "operators. Payload carries a single #901 routing field "
                    "(truth|relevance) but stays NEUTRAL — no op_type hint; the "
                    "customer agent decides semantics and writes operators via the "
                    "normal API. Gated on registered sourceKind (any tier, D3); hard "
                    "cap 200 candidates/cycle (D4); top_k is hard-clamped to 100 so an "
                    "agent cannot inflate the per-cycle recall budget. Empty results "
                    "(not errors) when there is nothing to see (D8).",
        risk="read",
        http_policy=True,
        sdk_method="_get_cross_lens_candidates",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_find_cross_lens_candidates(
    threshold: float = 0.72,
    max_candidates: int = 200,
    routing: str = "truth",
    top_k: int = 20,
) -> dict:
    """Cross-lens candidate discovery (READ-ONLY, #438 bring-your-own-agent).

    Surface unverified candidate pairs between Points from DIFFERENT sources
    (cross-stream discovery over the vector index) with lens pair, cosine
    similarity, point context, and dedup vs existing operators. The payload
    carries a single #901 routing field ("truth"|"relevance") but stays
    NEUTRAL — no op_type hint; the customer agent decides semantics and
    writes operators via the normal API (no in-repo verifier, #438 D7).
    Gated on registered sourceKind (any tier, D3); hard cap 200
    candidates/cycle (D4). top_k is hard-clamped to 100 so an agent cannot
    inflate the per-cycle recall budget. Empty results (not errors) when
    there is nothing to see (D8). Never mutates the graph.
    """
    return _safe(_get_org_sdk()._get_cross_lens_candidates,
                 threshold=threshold, max_candidates=max_candidates,
                 routing=routing, top_k=top_k)
