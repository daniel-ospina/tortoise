# Archived sdk-method `refresh_confidence` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'refresh_confidence'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def refresh_confidence(self, scope: str = "changed", *,
                           claims: list[str] | None = None) -> dict:
        """Recompute confidence after changes — approved row 26, with the scope STATED.

        Row 26 requires the scope to be an ARGUMENT rather than a silent choice:
        *"Recompute confidence after changes. Two scopes: the changed nodes, or the whole
        graph — stated as a parameter, not chosen silently."*

          ``scope="changed"`` (the default) — the graph's dirty roots: the claims a
              write has already marked stale. This is ``compute_confidence()``'s no-arg
              path, which runs local EP over exactly those roots. ``claims=`` narrows it
              to a caller-supplied subset.
          ``scope="graph"`` — every live claim as an anchor, i.e. the whole graph.
              O(len(claims)) to enumerate and priced accordingly; it is the expensive
              answer and the only way to reach a belief a dirty flag never touched.

        ⛔ **"Every live claim" is the CLAIM population, not "every Point".** The walk
        passes ``point_kind="claim"``, so entities, sources, documents and events are
        never collected as anchors: they carry no operator inputs, so the only thing
        they could contribute is a longer enumeration that still answers with claim
        posteriors. ``list_knowledge`` takes ``kind=`` as the COLLECTION selector and
        forwards ``point_kind=`` to ``paginated_query`` (which filters ``pointKind``
        through the one shared kind expander), so leaving it unset walked every
        non-operator Point in the graph (#11609 P3 review F4).

        ⛔ **An empty anchor set is answered, not re-scoped.** It reaches
        ``compute_confidence(anchors=[])``, whose named ``no_factors`` result is the
        honest answer to "the whole graph holds no live claim". It must never fall
        through to ``compute_confidence()``'s no-arg path, which answers about the DIRTY
        ROOTS — a narrower question that comes back looking like a whole-graph pass,
        the exact failure the unknown-scope refusal below exists to prevent.

        ⛔ Any other value is REFUSED rather than defaulted. "Recompute something" is not
        a scope, and guessing one is wrong in both directions: a whole-graph pass is a
        cost the caller did not ask for, while a changed-nodes pass silently answers a
        narrower question than the caller asked — and both come back looking like a
        complete answer.

        Delegates to ``compute_confidence``, whose precedence is documented as
        ``factors > anchors > no-arg local EP over the dirty roots``; this method selects
        a branch of that one engine and adds no belief propagation of its own.
        """
        if scope == "changed":
            if claims:
                return self._compute_confidence(anchors=list(claims))
            return self._compute_confidence()
        if scope == "graph":
            anchors: list[str] = []
            offset = 0
            page = 200
            while True:
                chunk = self.list_knowledge(
                    kind="claim", point_kind="claim", limit=page, offset=offset)
                rows = chunk.get("results") or []
                anchors.extend(
                    row["id"] for row in rows if row.get("id")
                )
                if not chunk.get("hasMore") or not rows:
                    break
                offset += len(rows)
            # ``anchors=[]`` (never the no-arg path): an empty graph is a real answer
            # to "the whole graph", reported as ``no_factors`` over zero anchors.
            # The no-arg path would answer about the dirty roots instead — a different,
            # narrower question wearing the whole-graph label.
            return self._compute_confidence(anchors=anchors)
        raise ValueError(
            f"Unknown confidence scope {scope!r}. Row 26 defines exactly two: "
            "'changed' (the dirty roots) and 'graph' (every live claim). The scope is "
            "never chosen silently, so an unrecognised one is refused rather than "
            "defaulted."
        )
