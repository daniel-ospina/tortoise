# Archived sdk-method `list_knowledge` — REMOVED from the product surface (#11609).
#
# batch:   mcp-v2-hybrid
# reason:  replaced by the MCP v2 hybrid 2-layer surface (#17543, AD-6/AD-6b/AD-6e/AD-6g/AD-6h); clean break archived for recoverability
# source:  tortoise/sdk.py @ 047afff6939f648ed500c70b70a9d48ac376c075
#
# This file IS the source of record. To restore: copy each block below back into the
# file named in ITS OWN `verbatim from <path>` banner (one symbol can span more than
# one file), then run `uv run python tools/archive_surface.py check` (which fails
# while `archive/` and the live surface disagree).
#
# ⛔ NOT part of the product: not importable from `tortoise`, not served over MCP, and
#    not pointed at by any retired-forward name. Do not import this file.

ARCHIVED_KIND = 'sdk-method'
ARCHIVED_SYMBOL = 'list_knowledge'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def list_knowledge(self, kind: str = "claim", *,
                       point_kind: str | None = None,
                       id: str | None = None,
                       url: str | None = None,
                       entity_id: str | None = None,
                       agent: str | None = None,
                       wing: str | None = None,
                       limit: int = 20,
                       offset: int = 0,
                       include_retracted: bool = False,
                       **filters) -> Any:
        """One list method; ``kind=`` selects the collection (row 4).

        Browse and filter WITHOUT a text search. ``kind`` is a closed set and
        every value answers with the rows its own read returned:

          claim (default) — Points by pointKind/property filters, paged over a
              TOTAL order: ``{results, total, hasMore}``, so ``offset=`` walks it
              to completion.
          source — every PROVENANCE Source with its point count (the
              ``documentKind IS NULL`` partition, D10).
          source_reliability — one Source's derived reliability (``url=``
              required). It is its own arm because the read RECOMPUTES and caches
              the derivation, which is why the MCP door for it is not a read.
          batch — with ``id=``: one bundle's stamped artifacts; without: the most
              recent batch ids with their counts.
          namespace — installed pack namespaces with kind counts.
          topic — one entity's topic profile (``entity_id=`` required).
          diary — an agent's recent diary entries, newest first.

        Paging is a CONTRACT, not decoration (AIP-158, and this surface's own
        row 4): a list that hits its cap must say so and hand back a way to
        continue. ``claim`` publishes ``total``/``hasMore``; the tag read pages
        through :meth:`search_knowledge` (``mode="tag"``), because ``tag`` is not
        one of :data:`LIST_KNOWLEDGE_KINDS`. The
        collections that are inherently whole-vocabulary (``source``,
        ``namespace``, ``batch``) are bounded by ``limit`` and are documented as
        capped where they are capped, never silently short.
        """
        kind = (kind or "claim").strip().lower()
        if kind not in self.LIST_KNOWLEDGE_KINDS:
            raise ValueError(
                f"list_knowledge: unknown kind {kind!r}. Valid kinds: "
                f"{', '.join(self.LIST_KNOWLEDGE_KINDS)}")
        if kind == "claim":
            return self._paginated_query(
                kind=point_kind, skip=offset, limit=limit,
                include_retracted=include_retracted, **filters)
        if kind == "source":
            return self._list_sources()
        if kind == "source_reliability":
            if not url:
                raise ValueError(
                    "list_knowledge(kind='source_reliability') requires url= "
                    "— the reliability is derived for one Source")
            return self._get_source_reliability(url)
        if kind == "batch":
            if id:
                return self._list_batch(id)
            return self._list_batches(limit=limit)
        if kind == "namespace":
            return self._list_namespaces()
        if kind == "topic":
            if not entity_id:
                raise ValueError(
                    "list_knowledge(kind='topic') requires entity_id= — the "
                    "topic profile is per entity")
            return self._list_topics(entity_id)
        # kind == "diary"
        if not agent:
            raise ValueError(
                "list_knowledge(kind='diary') requires agent= — the diary is "
                "read per author")
        return self._diary_read(agent, last_n=limit, wing=wing)
