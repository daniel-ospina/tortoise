# Archived mcp-tool `tortoise_suggest_entry_points` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_suggest_entry_points'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_suggest_entry_points",
        id="surface.suggest_entry_points",
        description="Entity resolution — NL query → matching entities from the graph.",
        risk="read",
        http_policy=True,
        # #11609: the SDK method is private behind the container now; the handler
        # answers through `tortoise_search_knowledge(mode="entry_points")`.
        sdk_method="",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_suggest_entry_points(query: str, limit: int = 5,
                                  kind_filter: str | None = None) -> list[dict]:
    """Entity resolution — NL query → matching entities from the graph.

    Uses hybrid search (tortoise_fts_query) for semantic entity resolution.
    Falls back to string match (CONTAINS) if hybrid search unavailable.
    Returns [{id, name, kind, confidence}] in the read's own order — the search
    door applies the supersede order to its served page (``#14853``), so a
    replaced claim never leads its successor; the ``suggest_entry_points``
    FALLBACK sorts the match by confidence DESC and applies the same constraint
    after that sort. The response contract stays the four keys: the carrier is an
    internal input to the ordering, not a served field (read
    ``tortoise_search`` for the epistemic state).
    """
    # An empty query is NOT a resolution request. `search_knowledge(mode=
    # 'entry_points')` REFUSES the empty string (it is a text-driven read), but this
    # door's contract is "no hits" → `[]`, so the refusal is answered here rather than
    # turned into a `_SafeError` (#12951 review P1: the retired `suggest_entry_points`
    # call raised instead). Two halves, and only one of them is that refusal:
    #   * `""` — refused by the container, answered `[]` here; this door answered `[]`
    #     before the guard too (the hybrid read returned `[]`, and so did the fallback).
    #   * `"   "` — the container does NOT refuse a blank string (it answers `[]`), so
    #     this half is a DELIBERATE CHANGE made here: the raw string used to reach
    #     `tortoise_fts_query`, which matches EVERY row for a blank query (measured: 5
    #     rows at `limit=5`, 6 of 6 rows at `limit=50`), so a blank query answered with
    #     arbitrary entities. That is a false resolution answer, not an enumeration
    #     request, so it is answered `[]`.
    if not (query or "").strip():
        return []
    try:
        # #12297: THE RETURNED PAGE **IS** THE RESOLUTION RESULT SET, at
        # ``limit`` default 5 — far inside the shipped pool width of 40 — so an
        # armed rerank changes WHICH entities resolve rather than merely their
        # order, and there is no ``leg_trace`` here to disclose it: the
        # "membership probe reading a page smaller than the pool width" class
        # this PR's own docstring defines. ⛔ This function does NOT sort (it
        # returns ``_safe(...)``'s list as-is, see the return below); the
        # confidence-DESC sort lives in the SDK lane it mirrors,
        # ``search_knowledge(mode='entry_points')``, which opts out for its own
        # reason.
        results = _safe(_get_org_sdk()._tortoise_fts_query, query,
                        kind=kind_filter, limit=limit,
                        _rerank_candidates=False)
        # #3926: a _safe failure is an _SafeError (never a list), so the
        # list check alone is the failure gate — a row whose props carry a
        # user key named "error" must still resolve.
        if isinstance(results, list) and results:
            return [{"id": r["id"], "name": r.get("content", ""),
                     "kind": r.get("point_kind", ""),
                     # #11702 cycle 17: stated exactly, because `.get(k, 0.0)`
                     # and `(… or 0.0)` are the SAME for every reachable value
                     # — this line is not a behaviour change and must not be
                     # read as one. An absent belief contributes `0.0` to an
                     # ADDITIVE score, which is the additive identity: the
                     # score is then the similarity half alone, the same choice
                     # `GraphRanker` makes when it drops the belief term. (The
                     # MULTIPLICATIVE gate is where the identity is 1.0 and
                     # absence must sort last — see `_claim_rank`.) The `or`
                     # form is kept so a `None` can never reach `round()`; the
                     # hit's own ``ep.ep_state`` says why, and a caller that
                     # needs that disclosure reads it from `tortoise_search`
                     # (this tool's response contract is {id,name,kind,confidence}
                     # and does not carry the state).
                     "confidence": round(
                         0.5 * r.get("scores", {}).get("rrf", 0.0) +
                         0.5 * (r.get("ep", {}).get("confidence_mean") or 0.0), 4)}
                    for r in results]
    except Exception:
        pass
    return _safe(_get_org_sdk().search_knowledge, query,
                 mode="entry_points", kind=kind_filter, limit=limit)
