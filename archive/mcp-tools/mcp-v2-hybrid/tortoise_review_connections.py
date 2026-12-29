# Archived mcp-tool `tortoise_review_connections` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_review_connections'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_review_connections",
        id="surface.review_connections",
        description="Review graph connections (READ-ONLY — never mutates the graph). "
                    "Hygiene counterpart to connect: mode=add surfaces related-but-missing "
                    "connections as suggestions {from, to, suggested_relation, reason, "
                    "similarity} (nudge, don't enforce; pairs extracted from the SAME "
                    "DOCUMENT Source are EXCLUDED — shared provenance is not a missing "
                    "connection — while a shared capture-session Source is a window, not a "
                    "document, and excludes nothing, so a short or empty add list is the "
                    "exclusion working, not a graph with nothing to connect); "
                    "mode=prune flags illogical/stale "
                    "IMPL/NAND connections {from, to, relation, issue, suggested_action, "
                    "detail} with issue in (contradictory, stale, contested) and action in "
                    "(review, prune, re-point); mode=both runs both and returns "
                    "{add: [...], prune: [...]}. Optional scope (topic text or Point id) "
                    "narrows the candidate pool to the retrieval-NEAREST points — a focus "
                    "filter, not an exact-match or relevance gate (mode=add also applies "
                    "similarity_threshold; mode=prune has no similarity bar).",
        risk="read",
        http_policy=True,
        sdk_method="_review_connections",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_review_connections(mode: str = "both", scope: str | None = None) -> dict:
    """Review graph connections (READ-ONLY) — the hygiene counterpart to connect.

    mode=add: surface related-but-MISSING connections as suggestions
        {from, to, suggested_relation, reason, similarity} — nudge, don't
        enforce (the agent decides, then acts via operator_action/create_edge).
    mode=prune: flag illogical/stale IMPL/NAND connections
        {from, to, relation, issue, suggested_action, detail} with
        issue in (contradictory, stale, contested) and suggested_action in
        (review, prune, re-point).
    mode=both: run both, return {add: [...], prune: [...]}.
    scope: optional topic text or Point id — narrows the candidate pool to the
        retrieval-NEAREST points. A focus filter, not an exact-match or
        relevance gate: near-but-not-exact is intended, and a scope matching
        nothing normally still returns its nearest neighbours — though a
        degraded single-leg run can score every hit 0 and return nothing. The
        result is empty when retrieval returns nothing, when every retrieved id
        is dropped (RRF score <= 0, e.g. the TF-IDF fallback, or an
        operator/terminal/outdated / [MITIGATION] row), or — for mode=add —
        when no candidate pair clears similarity_threshold. mode=prune applies
        no similarity bar.

    Never mutates the graph.
    """
    return _safe(_get_org_sdk()._review_connections, mode=mode, scope=scope)
