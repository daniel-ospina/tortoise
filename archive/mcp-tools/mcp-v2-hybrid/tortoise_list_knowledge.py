# Archived mcp-tool `tortoise_list_knowledge` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_list_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_list_knowledge",
        id="surface.list_knowledge",
        description="One list method; kind selects the collection (#4282 row 4). Browse "
                    "and filter WITHOUT a text search. kind: claim (default) = Points "
                    "by pointKind/property filters, paged over a total order with "
                    "{results,total,hasMore}; source = every provenance Source with its "
                    "point count; source_reliability = one Source's derived reliability "
                    "(url required — recomputes and caches the derivation); batch = one "
                    "bundle's stamped artifacts with id, or the recent batch ids "
                    "without; namespace = installed pack namespaces with kind counts; "
                    "topic = one entity's topic profile (entity_id required); diary = an "
                    "agent's recent diary entries (agent required).",
        # ⛔ maintenance, NOT read: one arm refreshes a stored projection —
        # its `source_reliability` arm reaches the caching
        # `get_source_reliability`, which recomputes and re-caches `s.reliability` — and #4122
        # refuses a read-only hint over a declared read-through write (the declaration is
        # `READ_THROUGH_WRITE_METHODS` in `tests/tool_surface_capabilities.py`). A
        # `graphs:read` key can still call it: maintenance is the tier for exactly that
        # shape — it just does not auto-approve.
        risk="maintenance",
        http_policy=True,
        # Custom handler, REAL binding — see `tortoise_search_knowledge` above.
        sdk_method="list_knowledge",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_list_knowledge(kind: str = "claim",
                            point_kind: str | None = None,
                            id: str | None = None,
                            url: str | None = None,
                            entity_id: str | None = None,
                            agent: str | None = None,
                            wing: str | None = None,
                            limit: int = 20,
                            offset: int = 0,
                            include_retracted: bool = False) -> Any:
    """One list method; `kind` selects the collection (#4282 row 4).

    kind: claim | source | source_reliability | batch | namespace | topic | diary.
    Browse and filter without a text search; an unknown kind refuses naming the
    valid set.
    """
    # ⛔ `_row_section_envelope` at the CONTAINER boundary (#11609 lane P11):
    # `source` / `batch` (id-less) / `namespace` / `diary` are lists and ship
    # `{"result": [...]}` as their absorbed doors did; `claim`'s page,
    # `source_reliability`, `topic` and `batch` with an `id` are mappings and are
    # returned untouched — the default arm's `{results,total,hasMore}` keeps its
    # shape, which is the change the union annotation would have made.
    return _row_section_envelope(_safe(
        _get_org_sdk().list_knowledge, kind, point_kind=point_kind, id=id,
        url=url, entity_id=entity_id, agent=agent, wing=wing, limit=limit,
        offset=offset, include_retracted=include_retracted))
