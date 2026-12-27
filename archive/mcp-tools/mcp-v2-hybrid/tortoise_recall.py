# Archived mcp-tool `tortoise_recall` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_recall'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_recall",
        id="surface.recall",
        description="Epistemic recall — four intents via mode (preset + override). "
                    "mode='state' (UC1): current high-confidence state — "
                    "multiplicative confidence gate "
                    "(score = relevance^a × confidence^b × (1 + w_c·centrality)), "
                    "excludes superseded/deprecated/retracted by default "
                    "(include_superseded=True brings them back), object-centric "
                    "(Objects + their Points ranked together), surfaces the most "
                    "important arguments (operators), high-contention NANDs and "
                    "relevance modifiers, and flags contested claims with counter-evidence "
                    "attached (never rank-penalized). mode='gaps' (UC2): "
                    "load-bearing but under-supported claims — graph-structure "
                    "query (score = load/(1+support); load = outgoing IMPL+NAND, "
                    "support = incoming IMPL + Source edges; reads IMPL/NAND "
                    "operator-mediated or direct per the reification rule); needs "
                    "query (topic scope) or kind (population scan). mode='subgraph' "
                    "(UC3): complete connected subgraph for a seed/topic — "
                    "completeness-optimized (high recall, precision secondary), "
                    "returns {nodes, edges, stats}; needs seed (node id, Source url, "
                    "or topic text); depth 1-5, completeness core|full. "
                    "mode='custom': raw params, full control.",
        risk="read",
        http_policy=True,
        sdk_method="_recall_state",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_recall(query: str | None = None,
                    mode: str = "state",
                    kind: str | None = None,
                    limit: int | None = None,
                    include_superseded: bool = False,
                    min_confidence: float = 0.0,
                    relevance_exp: float | None = None,
                    confidence_exp: float | None = None,
                    centrality_weight: float | None = None,
                    seed: str | None = None,
                    depth: int | None = None,
                    completeness: str | None = None,
                    min_load: int | None = None,
                    max_support: int | None = None,
                    max_nodes: int | None = None) -> dict:
    """Epistemic recall — four intents via mode (preset + override pattern).

    mode="state" (default, UC1): "what is true and high-confidence right
    now". Multiplicative confidence gate
    (score = relevance^a × confidence^b × (1 + w_c·centrality)), excludes
    superseded/deprecated/retracted by default (include_superseded=True
    brings them back), object-centric (Objects + the Points about them
    ranked together), surfaces the most important arguments (operators),
    high-contention NANDs and mitigations, and flags contested claims with
    attached counter-evidence (never rank-penalized).

    mode="gaps" (UC2): load-bearing but under-supported claims — the weak
    links of a reasoning cycle. Graph-structure query (epistemic load vs
    epistemic support): score = load / (1 + support), with load = outgoing
    IMPL + outgoing NAND edges and support = incoming IMPL +
    extractedFrom→Source edges (reads IMPL/NAND whether operator-mediated
    or direct — reification rule). Requires ``query`` (topic scope) or
    ``kind`` (population scan). Preset: min_load=1, max_support=2, limit=20
    (all overridable).

    mode="subgraph" (UC3): the COMPLETE connected subgraph for a
    seed/topic — completeness-optimized (high recall, precision secondary),
    used before connecting a new document. Requires ``seed`` (node id,
    Source url, or topic text). Returns {nodes, edges, stats}.

    mode="custom": raw parameters, full control — params pass straight
    through to the state machinery with NO mode tuning (the underlying
    function defaults apply to anything unset). Mode-specific params
    (seed/depth/completeness/min_load/max_support/max_nodes) are NOT
    applicable to custom (custom is state-shaped).

    Per-mode defaults are set by the preset; every param is individually
    overridable per call.

    Returns {"mode": ..., "results": [...]} (state/gaps/custom — each result
    carries the standard SearchResult shape plus recall_ranking /
    gaps_ranking breakdowns) or {"mode": "subgraph", "nodes": [...],
    "edges": [...], "stats": {...}}.
    """
    if mode not in _RECALL_MODES:
        return _SafeError({
                       "mode": mode,
                       "error": f"recall mode {mode!r} not recognized — use "
                                f"state|gaps|subgraph|custom.",
                   })

    if mode == "gaps":
        results = _safe(
            _get_org_sdk()._recall_gaps, query, kind=kind,
            limit=limit if limit is not None else 20,
            min_load=min_load if min_load is not None else _RECALL_GAPS_DEFAULTS["min_load"],
            max_support=max_support if max_support is not None else _RECALL_GAPS_DEFAULTS["max_support"],
            include_superseded=include_superseded,
        )
    elif mode == "subgraph":
        results = _safe(
            _get_org_sdk()._recall_subgraph, seed or query,
            depth=depth if depth is not None else _RECALL_SUBGRAPH_DEFAULTS["depth"],
            completeness=completeness if completeness is not None else _RECALL_SUBGRAPH_DEFAULTS["completeness"],
            max_nodes=max_nodes if max_nodes is not None else 500,
        )
    elif mode == "custom":
        # Raw params, full control — no preset clamping.
        results = _safe(
            _get_org_sdk()._recall_state, query, kind=kind,
            limit=limit if limit is not None else 10,
            include_superseded=include_superseded,
            min_confidence=min_confidence,
            relevance_exp=relevance_exp if relevance_exp is not None else _RECALL_STATE_DEFAULTS["relevance_exp"],
            confidence_exp=confidence_exp if confidence_exp is not None else _RECALL_STATE_DEFAULTS["confidence_exp"],
            centrality_weight=centrality_weight if centrality_weight is not None else _RECALL_STATE_DEFAULTS["centrality_weight"],
        )
    else:  # state
        defaults = _RECALL_STATE_DEFAULTS
        results = _safe(
            _get_org_sdk()._recall_state, query, kind=kind,
            limit=limit if limit is not None else 10,
            include_superseded=include_superseded,
            min_confidence=min_confidence,
            relevance_exp=relevance_exp if relevance_exp is not None else defaults["relevance_exp"],
            confidence_exp=confidence_exp if confidence_exp is not None else defaults["confidence_exp"],
            centrality_weight=centrality_weight if centrality_weight is not None else defaults["centrality_weight"],
        )

    # _safe returns an _SafeError on SDK exceptions — surface it at the TOP
    # level so consumers never mis-parse results (#3926: never key presence).
    if isinstance(results, _SafeError):
        return {"mode": mode, **results}
    if mode == "subgraph":
        # recall_subgraph returns {nodes, edges, stats} — spread flat.
        return {"mode": mode, **results}
    return {"mode": mode, "results": results}
