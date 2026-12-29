# Archived mcp-tool `tortoise_refresh_confidence` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_refresh_confidence'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_refresh_confidence",
        id="surface.refresh_confidence",
        description="Recompute or seed a belief's confidence. Dispatches on SCOPE: "
                    "scope='dirty' (default) → dream the accumulated dirty subgraph; "
                    "scope='full' → whole-graph stabilization; scope='promote' → the "
                    "reviewer-gated draft→live promotion of point_id; "
                    "scope='baseline' → set point_id's Beta prior (alpha, beta). The two "
                    "scopes are stated as a parameter, never chosen silently.",
        risk="destructive",
        # #329, carried over with the container: whole-graph EP is CPU-heavy, so the
        # MCP surface excludes it for tenants and the REST route below is the
        # separately-budgeted path (MAX_DREAM_FULL_PER_HOUR, hosted_api). The policy
        # is the STRICTEST member's: `tortoise_dream` was `http_policy=False` and a
        # container that reaches it must be too. Disclosed consequence of the
        # #11609 lane B consolidation: `promote`/`baseline` are no longer ADVERTISED
        # over tenant HTTP MCP (they were) — the handler still answers them by name,
        # and the dream arms refuse over HTTP exactly as `tortoise_dream` did.
        http_policy=False,
        # SPLIT (disclosed), same reason as `tortoise_adjust_relationship`:
        # `promote_point` / `set_point_baseline` sit on a beta row that names two
        # destinations, so the SDK `def` waits on that ruling and this row is a custom
        # handler over the member handlers (`graph_overview`'s shape).
        sdk_method="",  # custom handler in mcp_server.py (dispatches per scope)

        # The REST route survives the container: this is the one HTTP door to whole-
        # graph EP and it is BUDGETED at the hosted layer, so retiring the tool row
        # must not retire the route with it.
        rest_spec=RestSpec(method="POST", path="/v1/dream"),
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_refresh_confidence(scope: str | None = None,
                                point_id: str | None = None,
                                full: bool = False,
                                dirty_only: bool = True,
                                max_hops: int = 2,
                                require_calibration: bool | None = None,
                                mode: str | None = None,
                                budget: int | None = None,
                                alpha: float | None = None,
                                beta: float | None = None) -> dict:
    """Recompute or seed a belief's confidence — dispatching on SCOPE (#4282 row 26).

    The approved surface states the two scopes of a confidence refresh as a
    PARAMETER rather than choosing silently (`beta-sdk-surface.md` row 26):

      scope='dirty'  (default) → dream the accumulated dirty subgraph. Was
                                 `tortoise_dream(dirty_only=True)`.
      scope='full'             → whole-graph EP stabilization. Was
                                 `tortoise_dream(full=True)`.
      scope='promote'          → the reviewer-gated draft→live promotion of
                                 `point_id`. Was `tortoise_promote_point`.
      scope='baseline'         → set `point_id`'s Beta prior (`alpha`, `beta`).
                                 Was `tortoise_set_point_baseline`.

    ⚠️ RECORDED DISAGREEMENT, not decided here: `docs/product/sdk-rename-table.md`
    §C3b and `bridge-table.md` §D2c record that the beta doc names the promote and
    baseline states as FIELDS on `update_knowledge`, while this map places them in
    `refresh_confidence`. The map is owner-approved, so this door follows it and
    the disagreement stays visible there — reopening it is an owner decision, not
    a build step.

    `scope=None` resolves to 'dirty' (plus `full=True` ⇒ 'full') so the two
    dream call shapes that existed keep working verbatim through the shim.

    ⛔ ONE ARM PER CALL, and the knobs follow the arm (#12915 final review, F2-b):
    the four scopes take disjoint keyword sets. A point_id scope (`promote`,
    `baseline`) REFUSES `full`/`dirty_only`/`max_hops`/`require_calibration`/
    `mode`/`budget` rather than dropping them, exactly as the dream scopes
    already refuse `point_id`/`alpha`/`beta`; and an explicit `scope='dirty'`
    REFUSES `full=True`, which would otherwise be dropped because the dream arm
    derives `full` from the scope. Bound, stated in the handler: the three knobs
    whose defaults are not `None` (`full=False`, `dirty_only=True`,
    `max_hops=2`) are refused when they DIFFER from the default, because an
    explicit pass of the default value is indistinguishable from omission at
    this boundary.

    ⛔ HTTP-EXCLUDED (#329), and the refusal is TOTAL rather than per-arm: the
    registry policy that guards an `http_policy=False` tool requires the handler to
    reject HTTP as its FIRST statement, because an unadvertised tool is still
    callable BY NAME. Whole-graph EP is CPU-heavy and must not be reachable over the
    tenant HTTP surface, so the STRICTEST arm sets the policy for the tool. The
    DISCLOSED consequence of the #11609 lane B consolidation: `scope='promote'` and
    `scope='baseline'` are no longer advertised over tenant HTTP MCP (they were,
    as `tortoise_promote_point` / `tortoise_set_point_baseline`); they remain
    callable by name on the stdio/operator surface, and the REST door to whole-graph
    EP survives as `POST /v1/dream`, separately budgeted at the hosted layer.
    """
    if _transport_mode.get() == "http":
        return _http_excluded_error()
    if scope is None:
        scope = "full" if full else "dirty"
    if scope not in ("dirty", "full", "promote", "baseline"):
        return _SafeError({
            "error": (f"refresh_confidence: unknown scope {scope!r} — the "
                      "documented values are 'dirty' (the changed nodes), "
                      "'full' (the whole graph), 'promote' and 'baseline'."),
            "code": ERR_INVALID})
    if scope in ("dirty", "full"):
        if full and scope == "dirty":
            # ⛔ The SAME one-arm rule, one arm over (#12915 final review, P2):
            # `scope` and `full=` both name the mechanism, and a `full=True` on
            # an explicit `scope='dirty'` was silently DROPPED —
            # `tortoise_dream(full=(scope == "full"))` is computed from the scope,
            # so the caller asking for a whole-graph pass got a dirty dream with
            # no signal. `scope=None, full=True` is the supported spelling (it
            # RESOLVES to 'full' above); naming both is a contradiction.
            return _SafeError({
                "error": ("refresh_confidence(scope='dirty', full=True) names "
                          "two mechanisms — `full=True` is what selects the "
                          "whole-graph scope. Pass scope='full' (or omit scope "
                          "and let full=True resolve it) instead of asking for "
                          "a dirty pass and a whole-graph one in the same call."),
                "code": ERR_INVALID})
        if point_id is not None or alpha is not None or beta is not None:
            return _SafeError({
                "error": (f"refresh_confidence(scope={scope!r}) stabilizes a "
                          "subgraph and takes no point_id/alpha/beta — those "
                          "belong to scope='promote' and scope='baseline'."),
                "code": ERR_INVALID})
        return tortoise_dream(full=(scope == "full"), dirty_only=dirty_only,
                              max_hops=max_hops,
                              require_calibration=require_calibration,
                              mode=mode, budget=budget)
    if not point_id:
        return _SafeError({
            "error": (f"refresh_confidence(scope={scope!r}) requires point_id — "
                      f"scope names HOW to refresh, point_id names WHAT."),
            "code": ERR_INVALID})
    # ⛔ A keyword the chosen arm cannot record is REFUSED, never dropped — the
    # rule this container's siblings state in their own headers
    # (#12915 final review, F2-b). This door refused the point_id-scope fields on
    # the two DREAM scopes but not the reverse, so
    # `refresh_confidence(scope='promote', point_id='p1', mode='full', budget=7)`
    # returned success with both knobs silently discarded: a caller who asked for
    # a whole-graph pass got a single promotion and no signal that the rest was
    # ignored. Impact is small (`{ok: 1}`, the promotion does happen) but the
    # class is the one this batch exists to remove — it is exactly the defect the
    # `tortoise_adjust_relationship` header cites as the reason
    # `tortoise_operator_action` was retired (`credibility` dropped on a write).
    #
    # ⚠️ BOUND, stated rather than implied: `full`, `dirty_only` and `max_hops`
    # carry NON-None defaults (`False`, `True`, `2`), so an explicit pass of
    # exactly the default is indistinguishable from omission at this boundary.
    # Those three are refused only when they DIFFER from the default — which is
    # every pass whose value could have changed a dream. The three
    # `None`-defaulted knobs (`require_calibration`, `mode`, `budget`) are refused
    # on any non-`None` value. Widening this would need the parameters to default
    # to `None`, i.e. a change to the advertised tool's input schema, which is not
    # this fix.
    stray = [name for name, stated in (
        ("full", bool(full)),
        ("dirty_only", bool(dirty_only) is not True),
        ("max_hops", max_hops != 2),
        ("require_calibration", require_calibration is not None),
        ("mode", mode is not None),
        ("budget", budget is not None),
    ) if stated]
    if stray:
        return _SafeError({
            "error": (f"refresh_confidence(scope={scope!r}) takes no "
                      f"{', '.join(stray)} — those belong to scope='dirty' or "
                      "scope='full', the dream arms. The two mechanisms are "
                      "different (this scope promotes or seeds ONE belief), so "
                      "recording the scope and dropping the knobs would return "
                      "success for a pass that never ran. Send the dream knobs "
                      "to a dream scope, or drop them here."),
            "code": ERR_INVALID})
    if scope == "promote":
        if alpha is not None or beta is not None:
            return _SafeError({
                "error": ("refresh_confidence(scope='promote') promotes a draft "
                          "and takes no alpha/beta — use scope='baseline' to set "
                          "the Beta prior."),
                "code": ERR_INVALID})
        return tortoise_promote_point(point_id)
    if alpha is None or beta is None:
        return _SafeError({
            "error": ("refresh_confidence(scope='baseline') requires alpha and "
                      "beta — the Beta prior's two shape parameters."),
            "code": ERR_INVALID})
    return tortoise_set_point_baseline(point_id, alpha, beta)
