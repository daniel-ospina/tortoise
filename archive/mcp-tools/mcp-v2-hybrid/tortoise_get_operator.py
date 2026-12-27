# Archived mcp-tool `tortoise_get_operator` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_get_operator'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_get_operator",
        id="surface.get_operator",
        description=("Get an operator Point by ID. Returns all properties including "
                     "annotation dimensions. TORTOISE_RECORD_SERVE armed: a found answer names the store; residency=not-hot when unseeable."),
        risk="read",
        http_policy=True,
        sdk_method="_get_point",  # get_operator uses get_point + is_operator check
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_get_operator(id: str) -> dict:
    """Get an operator Point by ID. Returns all properties including annotation dimensions.
    Raises error if the Point is not an operator.
    Alias → get(id, type='operator') (epic #888 W3).

    ⚠️ Extending its registry `description` (see `tool_registry.py`) is safe here
    ONLY because `tortoise_get_operator` is a RETIRED name, and both gates that
    would otherwise move are keyed to LIVE entries: a live description is
    snapshotted into `config/surface-manifest.yml`'s `job:` field and compared by
    `tools/surface_manifest.py check`, and the served row's handler docstring is
    digested by `tools/surface-guard.py`. The retired row carries `use_instead`
    and NEITHER a `job:` nor a `served_from`, so nothing derives a GATE from this
    entry's `description` — though its `use_instead`/`sdk_method`/`http_policy` ARE
    still compared, and the description is still what the RETIRED shim advertises.
    Editing the live `tortoise_get_entity` text is the change that needs the owner's
    approval and a manifest re-cut.

    ⚠️ ARMED MODES (`TORTOISE_RECORD_SERVE`) change TWO of those sentences (#12941):
    a found operator also names the store that answered (`servedFrom` /
    `fallbackReason`), and an answer no reachable store could SEE returns
    `residency: "not-hot"` — which is an IMPAIRMENT, deliberately not the "not an
    operator" error, because a store that could not see the node cannot establish
    anything about the graph. A genuine non-operator Point still answers the plain
    `{"error": "Point … is not an operator"}` dict, and an established absence is
    still `{}`.

    With `TORTOISE_RECORD_SERVE` unset the seam is never consulted and the answer is
    the pre-#12941 one — BUT the residency marker is armed SEPARATELY: with
    `TORTOISE_RESIDENCY` on, a cache that declares itself PARTIAL and does not cover
    the id still answers `{"residency": "not-hot"}` here, exactly as on every other
    point door (#7952). Neither flag is set by default."""
    # #12941: this door reads a POINT by id, so it honours the record seam like
    # `tortoise_get_point` does — an operator written and then verified must not
    # read back ABSENT (the issue's own measured population: 5 operators in the
    # record, 0 in the cache).
    point = _read_point_served(id)
    # _safe reports ANY failure as an _SafeError — itself a dict subclass — so
    # the non-operator guard below would match a failed call and fabricate a
    # domain fact ('is not an operator'), discarding the real cause. Surface
    # the typed failure FIRST (#4576; same pattern as #3926).
    if isinstance(point, _SafeError):
        return point
    if isinstance(point, dict) and point.get("residency") == "not-hot" \
            and "id" not in point:
        # ⛔ `not-hot` is an IMPAIRMENT, not a domain fact. Without this arm the
        # guard below would read a dict with no `is_operator` and answer "Point
        # … is not an operator" — inventing a fact about the graph from a store
        # that could not see it, which is the #4576 class in the other direction.
        return point
    if isinstance(point, dict) and point and not point.get("is_operator"):
        # ⛔ DELIBERATELY a plain dict, NOT `_SafeError` (#4576, pinned by
        # `test_get_operator_still_rejects_real_non_operator` and named as a
        # deliberate residual in `tortoise/activation_scorecard.py`'s refusal
        # telemetry contract): this is a SUCCESSFUL fetch reporting a domain fact,
        # not a refused call. Typing it would classify it `exec_error`/`safe_error`
        # and hand a caller a failure verdict for an answer that arrived.
        # #11153's verdict flip does NOT reach it, on purpose.
        return {"error": f"Point {id!r} is not an operator"}
    return point
