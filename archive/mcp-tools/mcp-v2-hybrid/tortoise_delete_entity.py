# Archived mcp-tool `tortoise_delete_entity` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_delete_entity'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_delete_entity",
        id="surface.delete_entity",
        description="Delete any entity by ID. DESTRUCTIVE — cannot be undone. "
                    "dry_run=True previews the node(s) and every edge that would be "
                    "removed and changes nothing.",
        risk="destructive",
        http_policy=True,
        sdk_method="_delete_entity__svc",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_delete_entity(id: str, dry_run: bool = False) -> dict | bool:
    """Delete any entity by ID.

    dry_run=True returns a preview dict naming the node(s) and every edge
    that would be removed, and changes nothing; dry_run=False (default)
    deletes and returns whether a node was found.
    """
    if dry_run:
        return _safe(_preview_delete_entity, _get_org_sdk(), id)
    return _safe(_get_org_sdk()._delete_entity__svc, id)

# ── verbatim from tortoise/mcp_server.py ──

def _preview_delete_entity(sdk, id: str) -> dict:
    # REVIEW-FIX P2 (#4057): the label→id-property table is IMPORTED, never
    # re-hardcoded. `_delete_entity` (sdk.py) and the replay fold
    # (`projection._delete_entity_by_id`) both read
    # `projection._CANONICAL_ENTITY_ID_PROPS`, so a local copy here could drift
    # — and drift makes this preview UNDER-report the blast radius (a label
    # whose id property moved would match nothing and silently drop out of the
    # count), which is the dangerous direction.
    from tortoise.projection import (
        _CANONICAL_ENTITY_ID_PROPS,
        secondary_entity_id_props,
    )
    proj = sdk._get_proj()
    seen: set = set()
    nodes: list[str] = []
    for label, prop in _CANONICAL_ENTITY_ID_PROPS:
        # Dedup by INTERNAL node id: a node carrying two matched labels
        # (`:Point:Object`) is deleted ONCE — the writer's first DETACH DELETE
        # removes it and the next label matches 0. Two DISTINCT nodes sharing
        # an id value are both deleted, and their internal ids differ, so
        # this neither over- nor under-counts. (Matches the writer, which
        # never dedups by logical id.)
        # #4649: the SAME OR-SET the writer and the replay fold use — primary
        # key first, the label's secondary key if the primary matched nothing.
        # A url-keyed :Source has no `id`, so without this the preview
        # UNDER-reports the blast radius (the dangerous direction).
        for match_prop in (prop, *secondary_entity_id_props(label)):
            # The fall-through condition must be the WRITER's, not "did this
            # key match anything": `_delete_entity` breaks on the DETACH
            # DELETE's count, so a primary key whose only match was ALREADY
            # deleted by an earlier label returns 0 and falls through to the
            # secondary key. Gating on a raw `hit` (any matched row, `seen` or
            # not) stops one label early and UNDER-reports the blast radius —
            # the dangerous direction on an irreversible op. Graph:
            # `(:Object:Source {id:X})` + `(:Source {url:X})` — the writer
            # deletes BOTH, a `hit`-gated preview claimed one.
            added = False
            for (internal,) in proj.g.query(
                f"MATCH (n:{label} {{{match_prop}:$id}}) RETURN ID(n)",
                params={"id": id},
            ).result_set:
                if internal in seen:
                    continue
                seen.add(internal)
                nodes.append(id)
                added = True
            if added:
                break
    # `_delete_entity` does NOT run the Tag GC (only `delete_point` does).
    edges = _preview_delete_edges(sdk, sorted(seen))
    return _preview_result(
        "tortoise_delete_entity", "delete",
        found=bool(nodes),
        target={"id": id},
        nodes_removed=len(nodes),
        edges_removed=len(edges),
        nodes=nodes,
        edges=edges,
    )
