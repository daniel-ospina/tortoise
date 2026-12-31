# Archived mcp-tool `tortoise_invalidate` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_invalidate'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_invalidate",
        id="surface.invalidate",
        description="Mark a Point outdated with a CORRECTS edge from the correcting Point. "
                    "dry_run=True previews the one-point transition + one edge and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_invalidate_point",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_invalidate(id: str, corrected_by_id: str,
                        dry_run: bool = False) -> dict:
    """Mark a Point outdated with a CORRECTS edge from the correcting Point.

    The `corrected_by_id` point CORRECTS the invalidated point.
    Returns {invalidated, id, corrected_by}.

    dry_run=True previews the transition (one point outdated, one CORRECTS
    edge added) and changes nothing; dry_run=False (default) applies it.
    """
    if dry_run:
        return _safe(_preview_invalidate, _get_org_sdk(), id, corrected_by_id)
    return _safe(_quota_gated(_get_org_sdk()._invalidate_point, "points",
                              truth_carried=True), id, corrected_by_id)

# ── verbatim from tortoise/mcp_server.py ──

def _preview_invalidate(sdk, id: str, corrected_by_id: str) -> dict:
    """Preview `tortoise_invalidate` — outdate ONE point, add ONE CORRECTS
    edge. Both lifecycle guards AND the writer's #5358 inverted-window
    precondition run first, mirroring the write's validation order and
    messages.

    The #5358 check reads its own clock, which precedes the writer's. The
    guarantee is therefore ONE-WAY, in the safe direction: the preview refuses
    whenever the write would refuse (a start inside the preview→write interval
    may be refused here and accepted there — conservative, never a false
    "the write will succeed"). Do NOT "fix" that asymmetry by dropping the
    shared call: a green preview must mean the write accepts."""
    if id == corrected_by_id:
        raise ValueError(
            f"invalidate_point: corrected_by cannot be the point itself ({id!r})"
        )
    old = sdk._assert_lifecycle_guard(
        id, method="invalidation", role="source", missing_ok=True)
    if old is None:
        return _preview_result(
            "tortoise_invalidate", "invalidate",
            found=False, invalidated=False,
            target={"id": id, "corrected_by": corrected_by_id},
            nodes_affected=0, edges_removed=0, edges_added=0,
        )
    sdk._assert_lifecycle_guard(
        corrected_by_id, method="invalidation", role="corrector")
    # #5358: mirror the writer's inverted-window precondition — the SAME
    # shared check `invalidate_point` runs — so the preview cannot report
    # "would invalidate" for an input the write refuses (#4057's contract:
    # a preview over an input the write would reject must reject it too).
    # `_preview_supersede(transfer_edges=False)` reuses this function, so it
    # inherits the check.
    from datetime import datetime, timezone
    sdk._assert_window_start_not_inverted(
        id, datetime.now(timezone.utc).isoformat())  # noqa: UP017
    # The writer is `MATCH (a:Point {id:$new}), (b:Point {id:$old}) MERGE
    # (a)-[:CORRECTS]->(b)` — it binds EVERY matching pair, stamps EVERY
    # matching old node, and the MERGE adds only pairs that lack the edge.
    proj = sdk._get_proj()
    n_old = proj.g.query("MATCH (b:Point {id:$o}) RETURN count(b)",
                        params={"o": id}).result_set[0][0]
    pairs_added = proj.g.query(
        "MATCH (a:Point {id:$n}), (b:Point {id:$o}) "
        "WHERE NOT (a)-[:CORRECTS]->(b) RETURN count(*)",
        params={"n": corrected_by_id, "o": id},
    ).result_set[0][0]
    edges = [{"type": "CORRECTS", "from": corrected_by_id, "to": id}
             for _ in range(pairs_added)]
    return _preview_result(
        "tortoise_invalidate", "invalidate",
        found=True, invalidated=True,
        target={"id": id, "corrected_by": corrected_by_id},
        nodes_affected=n_old,
        nodes_removed=0,
        edges_removed=0,
        edges_added=len(edges),
        status={"id": id, "from": old.get("status") or "live",
                "to": "outdated", "outdated": True},
        edges=edges,
    )
