# Archived mcp-tool `tortoise_create_operator` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_create_operator'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_create_operator",
        id="surface.create_operator",
        description="Create an operator connecting Points. "
                    "op_type: IMPL, NAND, coherence, composedOf, decomposesInto, contains, wraps. "
                    "semantics: the Layer-2 meaning (addresses, supports, refutes, "
                    "mutuallyExclusive, hasPart, related, …) — it resolves the direction.",
        risk="write",
        # ⛔ NOT idempotent, and it must not say it is (#10849). The tier default
        # (write → idempotentHint False) is the correct answer here, so this
        # entry declares nothing. A retry of `create_operator` writes a SECOND
        # operator over the same endpoints: `sdk.create_operator` has no
        # adoption/existence check — `_find_operator`, the adopt-by-endpoint-set
        # path `ingest` uses, is called from `ingest`'s connection loop only
        # (`sdk.py:27339`, verified) — and its `_distinct_preserving_order`
        # collapse only removes repeats WITHIN one request. `ep.py` builds its
        # factor from the edge list, so the duplicate double-counts the claim's
        # EP weight. Declaring `idempotent=True` here (as this entry did until
        # #10849) advertised retry-safety to every MCP client through
        # `idempotentHint`, and is the exact hint that turns the wait-bound
        # refusal's "retry" into a duplicated edge.
        http_policy=True,
        sdk_method="_create_operator",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_create_operator(op_type: str, source_id: str, target_ids: Any,
                              direction: str = "bidirectional",
                              semantics: str | None = None) -> dict:
    """Create an operator connecting Points.
    
    op_type: 'IMPL' (A supports B), 'NAND' (A contradicts B),
             'coherence' (A is a NECESSARY CONDITION for B: an unmet condition
             drags B down, a met one never lifts it — #12067),
             'composedOf'/'decomposesInto'/'contains'/'wraps' → stored as hasPart edge.
    source_id: source/parent Point ID.
    target_ids: target/child Point IDs (1 for IMPL/NAND, N for part/whole).
    semantics: Layer-2 meaning — the closed vocabulary ('addresses',
      'supports', 'refutes', 'mutuallyExclusive', 'hasPart', 'related', …).
      Supplying it RESOLVES the direction: a one-way meaning records
      'unidirectional' (addresses / supports / refutes), a mutual one
      'bidirectional' (hasPart / mutuallyExclusive / mutuallySupportive).
      The basis used is recorded on the operator as 'direction_basis'. An
      unknown word warns and the write proceeds (warn-not-block). This is the
      write half of the three-layer relation model (#7852, owner-approved).
    direction: 'bidirectional' (default) or 'unidirectional' — EP propagation
      direction. Default is mutual (both directions); pass 'unidirectional'
      for a directed attack (attacker's truth penalizes the target, no
      back-pressure). An explicitly different value outranks `semantics`.

    → See /skill:tortoise-graph-reasoning for proper usage:
      annotation, mitigation, NAND constraints, veracity vs implication.
    """
    target_ids = _parse(target_ids)
    # #329 batch cap on operator target fan-out
    from tortoise.quota import MAX_OPERATOR_TARGETS
    if isinstance(target_ids, list) and len(target_ids) > MAX_OPERATOR_TARGETS:
        return _SafeError({"error": f"create_operator target_ids exceed the cap "
                                    f"({MAX_OPERATOR_TARGETS})",
                           "code": ERR_QUOTA})
    return _safe(_quota_gated(_get_org_sdk()._create_operator, "points",
                              abuse_weight=1, truth_carried=True),
                 op_type, source_id, target_ids,
                 direction=direction, semantics=semantics)
