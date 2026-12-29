# Archived mcp-tool `tortoise_compute_confidence` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_compute_confidence'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_compute_confidence",
        id="surface.compute_confidence",
        description="Compute confidence via EP belief propagation. "
                    "Returns {iterations, converged, confidences}. "
                    "#395: no-arg (no factors/anchors) runs LOCAL EP over "
                    "the dirty subgraph on stdio/embedded; over HTTP, the "
                    "no-arg path serves the graph-persisted dirty subgraph "
                    "(#1163) and only returns diagnostic "
                    "'no_dirty_state_http' when the graph is truly clean. "
                    "anchors+max_hops=None is "
                    "clamped to a bounded default over HTTP. "
                    "Calibration is required by default (#344): raises "
                    "CalibrationError on uncalibrated graphs. Pass "
                    "require_calibration=False to run on topology alone "
                    "(explicit opt-out).",
        risk="maintenance",
        # measured on #4122: call 2 starts from the value call 1 stored
        # (0.693315 -> 0.693320), so repeated calls DO have an additional effect
        idempotent=False,
        http_policy=True,
        sdk_method="_compute_confidence",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_compute_confidence(factors: Any = None,
                    evidence: Any = None,
                    anchors: Any = None,
                    max_hops: int = 1,
                    rel_filter: str = "IMPL|NAND",
                    direction: str = "both",
                    require_calibration: bool = True) -> dict:
    """Compute confidence via EP belief propagation. Returns {iterations, converged, confidences}.

    Pass anchors=[point_ids] for BFS subgraph selection.
    Calibration is required by default (#344): raises CalibrationError on
    uncalibrated graphs. Pass require_calibration=False to run on topology
    alone (explicit opt-out only).
    max_hops: BFS depth from anchors (default 1).
    rel_filter: edge types — "IMPL", "NAND", or "IMPL|NAND" (default).
    direction: IMPL traversal — "incoming", "outgoing", or "both" (default).

    #395 (delta C): no-arg (no factors/anchors) runs LOCAL EP over the dirty
    subgraph on stdio/embedded. Over HTTP the request-scoped SDK has no dirty
    state, so no-arg returns diagnostic "no_dirty_state_http" — factors or
    anchors are REQUIRED over HTTP. anchors + max_hops=None over HTTP is
    clamped to a deterministic bounded default (whole-component BFS is
    unbounded on a multi-tenant surface).
    """
    # #395 (delta C): HTTP no-arg is the disable-contract — a fresh
    # request-scoped SDK (mcp_auth.py:120) always has empty _dirty_roots, so
    # the no-arg path would silently return {} where today it runs whole-
    # graph EP (the #7288 timeout surface). Transport-aware branch lives in
    # the handler (precedent: _transport_mode checks at mcp_server.py:1304).
    # #1163: the graph is now the dirty-state source of truth — hydrate the
    # request-scoped SDK's persisted dirty roots; the diagnostic only fires
    # when the graph is TRULY clean (no persisted dirty state).
    if _transport_mode.get() == "http" and factors is None and anchors is None:
        sdk = _get_org_sdk()
        sdk._hydrate_dirty_roots()
        if not sdk._dirty_roots:
            return {"iterations": 0, "converged": True, "confidences": {},
                    "diagnostic": "no_dirty_state_http"}
    # anchors + max_hops=None over HTTP → clamp to a deterministic bounded
    # default (max_hops=None now means full connected subgraph — unbounded
    # BFS on a multi-tenant hosted surface is not acceptable).
    if _transport_mode.get() == "http" and max_hops is None:
        max_hops = 1
    factors = _parse(factors)
    evidence = _parse(evidence)
    anchors = _parse(anchors)
    return _safe(_get_org_sdk()._compute_confidence, factors, evidence,
                 anchors=anchors,
                 max_hops=max_hops, rel_filter=rel_filter,
                 direction=direction,
                 require_calibration=require_calibration)
