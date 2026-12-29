# Archived mcp-tool `tortoise_query_points_by_tag` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_query_points_by_tag'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_query_points_by_tag",
        id="surface.query_points_by_tag",
        description="DEPRECATED (Epic #888) — the raw-tag equivalent of "
                    "tortoise_search_knowledge(mode='tag', tag=, include_retracted=True): raw tag "
                    "rows incl. tombstones, NO terminal-status filter (unlike mode='tag'). It takes no "
                    "offset/page, so a truncated answer cannot be walked — keep that in mind "
                    "above 10000 tagged rows, where it truncates. "
                    "Kept for one release; will be removed in the next release — migrate now.",
        risk="read",
        http_policy=True,
        sdk_method="_query_points_by_tag",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_query_points_by_tag(tag: str) -> list[dict]:
    """DEPRECATED (Epic #888) — thin alias for `search_knowledge(mode="tag")`.

    Kept for one release with grace; will be removed in the next release.
    Migrate to: tortoise_search_knowledge(mode="tag", tag=tag, offset=0, limit=N),
    walking it while `hasMore` is true. The PAGED container returns
    {results, total, hasMore}; a bare un-paged tag read caps the RESPONSE at its own
    default and answers a plain list with no `hasMore`/`total`, so a large read through
    it cannot be told from a complete one — the loss this alias exists to avoid, and the
    #8447 §1 shape this tool's users would otherwise walk into.

    Note: reads the ACCESSOR, which returns the RAW tag population (tombstones
    included) — no `include_retracted=` is passed, and the container's `mode="tag"`
    default would exclude retracted points.

    #10602: the cap is this alias's own SLICE, because its whole purpose is the RAW,
    complete tag result set and the accessor it reads is unbounded — no container
    bound stands between the population and this response. The value is
    `_TAG_ALIAS_LIMIT` — a POPULATION-SIZED CAP, not a validated ceiling: no SDK limit
    guard runs on this path (see that constant's own comment, which this text must keep
    agreeing with), so it restores the pre-bound behaviour for any realistic tag and
    TRUNCATES above 10,000 tagged rows. The SERVED description of this tool says so out
    loud, because this signature offers no `offset`/`page` with which to walk the
    truncation.

    ⛔ #11609 lane P12: the body used to delegate to `tortoise_query`, which that lane
    ARCHIVED; it now reads the ACCESSOR its `RETIRED_USE_INSTEAD` pointer's `mode="tag"`
    arm reads (`_query_points_by_tag`), then slices the list itself, because
    this signature's callers were promised a bare list. ⛔ The accessor rather than the
    container METHOD: the container answers a page ({results, total, hasMore}) that this
    signature would have to unwrap, and an alias whose declared `sdk_method`/`risk="read"`
    does not advertise the container must not be routed through it (#4122, #4337) — the
    shape the two `test_..._alias_delegates` pins exist to catch.
    """
    # ⛔ The ACCESSOR, not the container — see the note on `tortoise_paginated_query`
    # above (the declared `sdk_method`, and #4122). This alias's contract is the RAW tag
    # population INCLUDING tombstones, so no terminal-status filter is applied here: that
    # is what `include_retracted=True` meant on the archived door's tag arm.
    rows = _safe(_get_org_sdk()._query_points_by_tag, tag, _record_reads=False)
    if not isinstance(rows, list):
        # A `_SafeError` (or any non-list refusal) must reach the caller as-is: slicing it
        # would turn a structured error into an empty answer — the #6146 wrong-empty class.
        return rows
    # #7983: record the page this call actually SERVES, not the whole population the
    # accessor read, so `f` is not biased high — the two steps the container performs.
    page = rows[:_TAG_ALIAS_LIMIT]
    if page:
        _ledger_record_page("Point", page, kind="lookup")
    # #15429: the accessor returns `properties(p)`, so this response carried the
    # same raw vectors the `mode="tag"` container did — this alias is the OTHER
    # door those rows leave by, and a leak fixed on one door is not fixed.
    return [_drop_vector_props(r) for r in page]
