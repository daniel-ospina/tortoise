# Archived mcp-tool `tortoise_delete_point` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_delete_point'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_delete_point",
        id="surface.delete_point",
        description="Delete a Point. DESTRUCTIVE — requires human confirmation. Cannot be undone. "
                    "dry_run=True previews the blast radius (the point and every edge that "
                    "would be removed) and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete_point_wrapped",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_delete_point(id: str, dry_run: bool = False) -> dict:
    """Delete a Point. DESTRUCTIVE — requires human confirmation. Cannot be undone.

    dry_run=True previews the blast radius — the point and every edge that
    would be removed — and changes nothing; dry_run=False (default) deletes.
    """
    if dry_run:
        return _safe(_preview_delete_point, _get_org_sdk(), id)
    return _safe(_get_org_sdk()._delete_point_wrapped, id)

# ── verbatim from tortoise/mcp_server.py ──

def _preview_delete_point(sdk, id: str) -> dict:
    # The writer's `MATCH (n:Point {id:$id}) DETACH DELETE n` deletes EVERY
    # matching Point, so count internal ids — not a hardcoded 1.
    proj = sdk._get_proj()
    internals = [row[0] for row in proj.g.query(
        "MATCH (n:Point {id:$id}) RETURN ID(n)",
        params={"id": id},
    ).result_set]
    edges = _preview_delete_edges(sdk, internals)
    # Tag GC is gated on the deleted point having a TAGGED edge.
    has_tags = bool(proj.g.query(
        "MATCH (n:Point {id:$id})-[:TAGGED]->() RETURN count(*) > 0",
        params={"id": id},
    ).result_set[0][0]) if internals else False
    tags = _preview_orphan_tags(sdk, internals) if has_tags else []
    return _preview_result(
        "tortoise_delete_point", "delete",
        found=bool(internals),
        target={"id": id, "label": "Point"},
        nodes_removed=len(internals),
        edges_removed=len(edges),
        tags_removed=len(tags),
        nodes=[id] * len(internals),
        edges=edges,
        tags=tags,
    )
