# Archived sdk-method `review_link_candidates` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'review_link_candidates'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def review_link_candidates(self, kind: str = "connections", *,
                               mode: str = "both",
                               scope: str | None = None,
                               candidate_type: str = "content",
                               limit: int | None = None,
                               threshold: float | None = None) -> Any:
        """Connections found but not made — READ-ONLY (row 10).

        The review queue for links the graph has not asserted. Dispatch is by
        argument, as the bridge table records for this target:

          connections (default) — related-but-missing suggestions and illogical or
              stale links (``mode`` selects add / prune / both; ``scope`` narrows
              the pool to the retrieval-nearest points).
          dedup — the deduplication review queue (``candidate_type`` selects the
              content or entity queue).
          cross_lens — unverified cross-source candidate pairs over the vector
              index.

        Nothing here writes. Accepting a candidate is
        :meth:`link_entities` with its endpoints — never a side effect of reading
        the queue (the candidates-never-write contract, #438).

        ``limit`` bounds EVERY arm, not just ``dedup`` (#12951 review): the
        parameter is advertised on the public door, so an arm that dropped it
        answered with the callee's own bound while the caller believed it had
        asked for N — the silently-dropped-argument failure this surface exists
        to kill. ``None`` (the default) preserves each callee's bound exactly, so
        a caller that does not pass it gets byte-identical behaviour to before
        the fix: ``connections`` maps it onto ``add_limit``/``prune_limit``,
        ``cross_lens`` onto ``max_candidates`` (and ``top_k``, capped at the ANN
        pool), ``dedup`` onto its own ``limit``.
        """
        kind = (kind or "connections").strip().lower()
        if kind not in self.REVIEW_LINK_CANDIDATE_KINDS:
            raise ValueError(
                f"review_link_candidates: unknown kind {kind!r}. Valid kinds: "
                f"{', '.join(self.REVIEW_LINK_CANDIDATE_KINDS)}")
        if kind == "connections":
            extra = {} if limit is None else {
                "add_limit": limit, "prune_limit": limit}
            return self._review_connections(mode=mode, scope=scope, **extra)
        if kind == "dedup":
            extra = {} if limit is None else {"limit": limit}
            return self._list_dedup_candidates(
                candidate_type=candidate_type, **extra)
        extra = {} if limit is None else {
            "max_candidates": limit, "top_k": min(limit, CROSS_LENS_ANN_TOP_K)}
        return self._get_cross_lens_candidates(
            threshold=DEFAULT_THRESHOLD if threshold is None else threshold,
            **extra)
