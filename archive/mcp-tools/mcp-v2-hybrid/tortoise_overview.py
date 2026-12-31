# Archived mcp-tool `tortoise_overview` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_overview'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_overview",
        id="surface.overview",
        description="Graph orientation in one call — consolidates the list_*/status/health/"
                    "taxonomy/structure zoo. section: taxonomy|structure|structure_check|"
                    "pointkinds|tags|sources|namespaces|graphs|topics|health|status|stale. "
                    "Omit section → compact combined summary. topics requires entity_id.",
        risk="read",
        http_policy=True,
        sdk_method="",  # custom handler in mcp_server.py (dispatches to legacy tools)
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_overview(section: str | None = None,
                      entity_id: str | None = None,
                      days: int = 30,
                      limit: int = 50,
                      domain: str | None = None,
                      point_kinds: list[str] | None = None,
                      read: str | None = None,
                      source: str | None = None,
                      set: str | None = None,
                      decision: str | None = None) -> Any:
    """Graph orientation in one call — consolidates the list_*/status/health/
    taxonomy/structure zoo (epic #888 W3, PR #912).

    section selects one orient surface. The full set is `_OVERVIEW_SECTIONS`:
      taxonomy | structure | structure_check | pointkinds | tags | sources |
      namespaces | graphs | topics | health | status | stale | validate_domain |
      audit | dream_health | choices
    Each section returns exactly what the legacy tool returned.

    Omit section → compact combined summary: {section: result} for every section NOT in
    `_OVERVIEW_SUMMARY_SKIP` — `topics` (requires entity_id), the three #4282 additions
    and #15195's `choices` are excluded, so the default envelope stays the eleven keys
    it has always had (`_OVERVIEW_DEFAULT_SUMMARY_KEYS`). The UNCAPPED sections
    whose size grows with the graph's ROWS rather than its shape (a fixed
    vocabulary) are reported as bounded counts, never as rows, so the summary
    stays compact as the graph grows (#3510). Each number in a section's
    summary is in that section's OWN unit:
      `sources`         → {total, with_points, by_kind} in SOURCES (a group is
                          many source rows, so `by_kind` counts sources)
      `tags`            → {total, by_name} in TAGGED-POINT counts
      `pointkinds`      → {total, by_kind} in POINT counts
      `structure_check` → {total, by_rule} in VIOLATIONS
    Each `by_*` map keeps its top 20 groups and reports the folded remainder as
    the sibling `other`, in the same unit. Pass the matching section= for the
    full array.

    topics: entityProfile lite for an entity — requires entity_id.
    stale: Points not updated in N days — honors days/limit.
    """
    if section is None:
        combined: dict[str, Any] = {}
        answered = 0
        first_refusal: Any = None
        for sec in _OVERVIEW_SECTIONS:
            if sec in _OVERVIEW_SUMMARY_SKIP:
                # requires an argument, or is deliberately not part of the
                # default summary — see `_OVERVIEW_SUMMARY_SKIP`.
                continue
            result = _overview_section(sec, entity_id, days, limit,
                                       read=read, source=source, set=set,
                                       decision=decision)
            if isinstance(result, _SafeError):
                # #11153: a section that was REFUSED is remembered, not buried.
                # Folding it into `combined[sec]` puts the failure one level down
                # where neither the verdict flip nor the #8135 telemetry arm can
                # see it — so a total outage shipped `isError: false` on the
                # orientation door (measured, review round 6).
                if first_refusal is None:
                    first_refusal = result
            else:
                answered += 1
            # #3510: every data-proportional section is folded to bounded
            # counts here — the rows themselves stay behind the explicit
            # section= calls. `tags`/`pointkinds` fold in their section's own
            # magnitude (each group is one row, so a row count would be a
            # literal 1); `sources`/`structure_check` fold in rows.
            if sec == "sources":
                result = _overview_summary(result, "sourceKind", "by_kind",
                                           "points")
            elif sec == "tags":
                result = _overview_summary(result, "name", "by_name", "count",
                                           unit="magnitude")
            elif sec == "pointkinds":
                result = _overview_summary(result, "kind", "by_kind", "count",
                                           unit="magnitude")
            elif sec == "structure_check":
                result = _overview_summary(result, "type", "by_rule")
            combined[sec] = result
        if answered == 0 and first_refusal is not None:
            # NOTHING answered: this is a refused call, not an empty graph. Return
            # the refusal at the payload's TOP level, where the seam's
            # `_returned_safe_failure` gate flips the verdict and the telemetry row
            # stops reading `ok`.
            #
            # ⛔ RE-CONSTRUCTED, not returned as-is: `_SafeError.__init__` is what
            # RECORDS the failure, and the holder keeps only the last
            # `_MAX_RECORDED_SAFE_FAILURES` (8) of them — while this aggregate
            # builds eleven. Returning the first section's object verbatim handed
            # the seam a payload that had already been evicted, so on a TOTAL
            # outage whose per-section texts DIFFER the match missed and the wire
            # still said `isError: false` (measured, review round 7). Building a
            # new `_SafeError` from it re-records it as the most recent one.
            return _SafeError(dict(first_refusal))
        return combined
    if not isinstance(section, str):
        return _SafeError({"error": f"overview: section must be a string, got "
                                    f"{type(section).__name__}"})
    result = _overview_section(section.strip().lower(), entity_id, days, limit,
                               read=read, source=source, set=set,
                               decision=decision,
                               domain=domain, point_kinds=point_kinds)
    # #10085: a ROW section (a list) needs the structured payload its own alias
    # ships; see `_row_section_envelope`. Deliberately written as `return
    # result` for the non-row case rather than wrapping both arms: this return
    # is a NAME assigned from `_overview_section`, which is the shape
    # `tests/test_mcp_refusal_telemetry_9084.py`'s served-tool walk follows to
    # prove a refusal cannot escape as a plain dict.
    if not isinstance(result, (list, tuple)):
        return result
    return _row_section_envelope(result)
