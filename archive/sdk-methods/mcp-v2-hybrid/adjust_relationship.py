# Archived sdk-method `adjust_relationship` — REMOVED from the product surface (#11609).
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
ARCHIVED_SYMBOL = 'adjust_relationship'
ARCHIVED_BATCH = 'mcp-v2-hybrid'
ARCHIVED_FROM = 'tortoise/sdk.py'
ARCHIVED_AT = '047afff6939f648ed500c70b70a9d48ac376c075'

# ── verbatim from tortoise/sdk.py ──

    def adjust_relationship(self, operator_id: str, *,
                            bias: float | None = None,
                            precision: float | None = None,
                            consistency: float | None = None,
                            directness: float | None = None) -> dict:
        """Change how much an existing epistemic link contributes — approved row 25.

        Row 25: *"Change an existing epistemic link's strength. **Annotating a link is
        `update_knowledge` on it**"*. So this door moves the four graded dimensions that
        SCALE the link's EP weight; it is not the annotation door (``update_knowledge``),
        and it is not disagreement — that is a NAND (#2315).

        PARTIAL BY READ-MODIFY-WRITE, deliberately. ``annotate_operator`` takes all four
        terms because the four are AVERAGED, so it cannot express "change one": it would
        need a value for each. A caller of THIS row passes only the dimension(s) it is
        adjusting; every term it leaves out is read off the link's current annotation,
        coalescing to ``ANNOTATION_TERM_NEUTRAL`` (0.5) when the link was never rated —
        the same default the weight formula itself applies. An unstated term is therefore
        never silently reset to a value the caller did not choose.

        ⛔ The read-back is GUARDED, because a silent reset is the defect this shape can
        produce. ``get_point`` returns a TRUTHY dict carrying no node properties when
        nobody who could see the node was consulted (the #7952 residency marker), so
        "no ``annotator_bias`` on it" does NOT mean "never annotated". Writing neutral
        over a real annotation because the store could not be read is exactly the
        corruption the read-modify-write exists to avoid, so an unreadable node REFUSES
        instead of defaulting.
        """
        from .weights import ANNOTATION_TERM_NEUTRAL as _neutral

        point = self._get_point(operator_id)
        if not point or not point.get("id"):
            _rec_op = self._lookup_nodes_in_record(
                [operator_id], labels=("Point",)).get(operator_id)
            if _rec_op is not None:
                point = _rec_op[1]
        if not point:
            raise ValueError(f"Operator {operator_id!r} not found")
        if not point.get("id"):
            raise ValueError(
                f"Operator {operator_id!r} could not be read back, so its current "
                "annotation is unknown and a partial adjust would overwrite the terms "
                "the caller did not state. Nothing was written."
            )
        current = {
            "bias": point.get("annotator_bias"),
            "precision": point.get("annotator_precision"),
            "consistency": point.get("annotator_consistency"),
            "directness": point.get("annotator_directness"),
        }
        requested = {
            "bias": bias,
            "precision": precision,
            "consistency": consistency,
            "directness": directness,
        }
        for term, value in requested.items():
            if value is None:
                existing = current[term]
                requested[term] = _neutral if existing is None else existing
        return self._annotate_operator(
            operator_id,
            bias=requested["bias"],
            precision=requested["precision"],
            consistency=requested["consistency"],
            directness=requested["directness"],
        )
