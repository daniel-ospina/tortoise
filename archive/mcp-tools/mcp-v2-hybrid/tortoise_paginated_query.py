# Archived mcp-tool `tortoise_paginated_query` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'tortoise_paginated_query'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/tool_registry.py'
ARCHIVED_AT = '385aa763e7e730313026041fc4dfc3ead9943d4e'

# ── verbatim from tortoise/tool_registry.py ──

    ToolDefinition(
        name="tortoise_paginated_query",
        id="surface.paginated_query",
        description="DEPRECATED (Epic #888) — thin alias for "
                    "tortoise_search_knowledge(mode='full_text', offset=, limit=). "
                    "Kept for one release; will be removed in the next release — migrate now.",
        risk="read",
        http_policy=True,
        sdk_method="_paginated_query",
    ),

# ── verbatim from tortoise/mcp_server.py ──

def tortoise_paginated_query(kind: str | None = None,
                             skip: int = 0, limit: int = 20,
                             filters: Any = None,
                             include_retracted: bool = False) -> dict:
    """DEPRECATED (Epic #888) — thin alias for `search_knowledge(mode="full_text")`.

    Kept for one release with grace; will be removed in the next release.
    Migrate to: tortoise_search_knowledge(mode="full_text", kind=..., offset=skip,
    limit=limit, ...) — the SAME `_paginated_query` accessor this alias always read.

    ⛔ `filters=` HAS NO MCP SPELLING, and this alias is the last place it works
    (#11609 lane P12, measured). The archived `tortoise_query` forwarded an arbitrary
    property-filter dict into `_paginated_query`; `tortoise_search_knowledge` cannot,
    because the MCP wrapper refuses a tool function declaring `**kwargs` ("Functions with
    **kwargs are not supported as tools") while the SDK method's own `**filters` exists and
    works. So the shim answers through the SDK method DIRECTLY — a deprecated alias may,
    and its callers keep their whole call for the grace period — and the migration text
    says plainly that the container's named arguments are the MCP path, with the remaining
    property filters available on `TortoiseSDK.search_knowledge`/`list_knowledge`.

    ⛔ #11609 lane P12: the body used to delegate to `tortoise_query`, which that lane
    ARCHIVED, so the delegation goes to the container method its
    `RETIRED_USE_INSTEAD` pointer names. The non-string `kind` refusal is kept HERE
    (#12582) as well as on the container: an alias that answered `kind=True` as an
    empty page would re-introduce the wrong-empty class the door was fixed for.
    """
    filters = _parse(filters)
    if kind and not isinstance(kind, str):
        return _SafeError({"error": (
            f"kind must be a string naming a point kind — got "
            f"{type(kind).__name__} ({kind!r}). Omit kind= for no kind filter "
            f"(a falsy value such as False/0 already means that), or pass the kind "
            f"name (#12582).")})
    # ⛔ THE DOOR'S `filters=` CONTRACT DID NOT TRAVEL WITH THE DELEGATION (#11609 lane
    # P12 review, finding 1 — measured on a live `http_policy=True` tool). The first draft
    # of this body took `extra = filters if isinstance(filters, dict) else {}` and spread
    # it into the call, which is a DIFFERENT contract from the archived `tortoise_query`'s
    # three steps, and each step's absence is a served defect:
    #   · `include_retracted` inside the dict was not promoted to the parameter, so
    #     `filters={"include_retracted": True}` collided with the binding and raised a bare
    #     `TypeError: _paginated_query() got multiple values ...` BEFORE `_safe` was
    #     entered (a raise, not even the structured refusal);
    #   · `kind` / `skip` / `limit` inside the dict hit the same duplicate-keyword raise
    #     instead of the documented "Reserved filter key" refusal;
    #   · a non-mapping (an unparseable JSON string) was silently read as "no filters" —
    #     the accepted-and-dropped class — where `_public_filters` raises `TypeError`;
    #   · and `_record_reads` was passed THROUGH as a property filter, so a remote caller
    #     could still switch the read ledger off / get `total: 0` on a served read (#7983,
    #     the #6146 wrong-empty class).
    # Restored verbatim in ORDER (promote, scrub, refuse) because the order is the contract:
    # promotion first so `include_retracted` cannot be mistaken for a reserved-key
    # collision, the scrub before the refusal so a private switch is never reported as a
    # property name.
    if isinstance(filters, dict) and "include_retracted" in filters:
        filters = dict(filters)
        if not include_retracted:
            include_retracted = bool(filters.pop("include_retracted"))
        else:
            filters.pop("include_retracted")
    from tortoise.security import _RESERVED_FILTER_KEYS

    _filters = _public_filters(filters)
    _collide = sorted(set(_filters) & _RESERVED_FILTER_KEYS)
    if _collide:
        return _SafeError({"error": (
            f"Reserved filter key: {_collide[0]!r}. This name collides with "
            f"internal query parameters (kind, skip, limit, kind_<n>). "
            f"Rename the property.")})
    # ⛔ The ACCESSOR, not the container: this row's declared `sdk_method` is
    # `_paginated_query` (#4337's validator reads the handler's first hop), and claiming
    # `search_knowledge` would both falsify that cell and trip the #4122 read-through-write
    # rule — `search_knowledge` can reach a dream write, so a `risk="read"` alias may not
    # advertise it as its bound method. The container's `full_text` arm reaches THIS very
    # accessor one hop further in, so the caller is served identically either way, and the
    # `RETIRED_USE_INSTEAD` pointer still names the container because that is what NEW
    # callers should adopt.
    return _safe(_get_org_sdk()._paginated_query, kind, skip=skip, limit=limit,
                 include_retracted=include_retracted, **_filters)
