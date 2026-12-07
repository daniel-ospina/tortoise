"""Filing quality — did an ingest produce STRUCTURE, or only points?

## Why this exists (#15138 second half)

The owner's instruction (2026-12-04): *"as we add stuff we check it's filed
properly, because we had data in previous graphs that was only points because
the extractor was broken, and a lot of noise from poor extraction."*

The damage is measurable, not hypothetical.  Two namespaces of the same tenant,
measured in-app on 2026-12-04:

===========================  ========  ==========  =========  =========  ========  =========  =========
namespace                    points    operators   objects    subjects   sources   edges      shape
===========================  ========  ==========  =========  =========  ========  =========  =========
``team_{org}``               14,423    **0**       874        872        2,281     20,970     claims + entities, NO epistemic layer
canonical ``org_{org}``      14,916    2,241       7,886      1         2,286     68,541     populated at every layer
===========================  ========  ==========  =========  =========  ========  =========  =========

Fourteen thousand Points with **zero operators** is not a thin week; it is an
extractor that emitted claims and never wired them.  Nothing in the product
counted that, so it was discovered two years later by a hand census.

## What this module is — and is not

It is a **measurement**: for one ingest's produced set it counts the six node
classes the owner named, and it names the *shape* those counts form.  It is
wired into the capture receipt (``sdk._capture_session`` / the hosted lane) so
a regression is visible on the day it happens, and it backs
``tools/filing_quality_report.py``, which aggregates a graph.

⛔ **It never blocks a write and never raises into one.**  A capture that is
refused because it filed badly would be the cap-refusal mistake the owner
already rejected (#13989: *curate, don't refuse*).  The measurement is additive
and fail-soft by construction — a measurement failure is reported as
``unmeasurable`` with its reason, never as a passing verdict and never as an
error.

## The source of the counts is the GRAPH, not the writer's intent

Every produced node is already stamped with ``source_session`` and ``eventId``
by the capture's provenance stamp (``sdk._stamp_capture_provenance``), for
minted Points *and* for the reified operators (#2552, #4936).  So the shape is
read back from what landed, not from what the extractor said it would write —
the #3778/#2949 rule: *the reply describes the graph*.

Two entry points, deliberately different in cost:

* :func:`measure` takes the **ids the ingest just wrote**, so every query is
  seeded by ``n.id IN $ids`` against a ``:Point(id)`` RANGE index (verified:
  ``CALL db.indexes()`` lists it).  The WORK is bounded by the produced set, not
  by the graph — this is the per-capture path.
  ⚠️ RESIDUAL, stated rather than implied: whether FalkorDB's planner actually
  takes that index for an ``IN`` list is the planner's decision and is NOT
  asserted here (``PROFILE`` on this shape returns an opcode list, not a plan).
  What is stated is the bound the query EXPRESSES, not a measured plan.
* :func:`measure_for_session` starts from ``source_session``, which is a scanned
  property (it has no index).  It is the **census** path — right for a report
  over a bounded window, wrong to run on every request.

## The verdicts, and what each one actually distinguishes

:data:`VERDICTS` is the closed set.  ``thin`` exists so that a genuinely small
session is not reported as a defect, and ``points_only`` exists so that a
*structured absence* is.  The bands below are declared **bands**, not measured
constants: no reading in this repo calibrates them, and a caller that wants
different ones passes them in.  What is *not* a band is the emptiness test —
``operators == 0 and objects == 0 and subjects == 0`` is exact.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "NO_OPERATOR_MIN_POINTS",
    "SPARSE_MIN_POINTS",
    "THIN_MAX_POINTS",
    "VERDICTS",
    "FilingShape",
    "classify",
    "format_report",
    "measure",
    "measure_for_session",
    "receipt_block",
]

#: At or below this many claims, "no structure" is a small session, not a
#: finding.  A BAND, not a measurement — see the module docstring.
THIN_MAX_POINTS = 3

#: From this many claims up, *zero operators* is the ``team_{org}`` shape and is
#: named ``no_operator_layer`` even when entities are present.
NO_OPERATOR_MIN_POINTS = 5

#: From this many claims up, structure below :data:`SPARSE_STRUCTURE_PER_POINT`
#: is reported as ``sparse`` — advisory only, never a defect verdict.
SPARSE_MIN_POINTS = 20

#: ``(operators + objects + subjects) / points`` below which a populated graph
#: is called ``sparse``.  A BAND set BELOW the sparser of the two measured
#: 2026-12-04 namespaces (``team_{org}``: 1,746 structure nodes over 14,423
#: claims = 0.121; canonical ``org_{org}``: 10,128 over 14,916 = 0.679), so a
#: populated graph must sit well under the worst measured namespace before it
#: is called sparse — the band is advisory, not a measured constant.
SPARSE_STRUCTURE_PER_POINT = 0.02

#: The closed verdict set.  Adding a member is a vocabulary change — readers
#: switch on these strings, so a new one needs its reader updated in the same
#: change.
VERDICTS: tuple[str, ...] = (
    "structured",
    "sparse",
    "no_operator_layer",
    "points_only",
    "thin",
    "empty",
    "not_applicable",
    "unmeasurable",
)


@dataclass(frozen=True)
class FilingShape:
    """What one ingest actually produced, and what shape that forms.

    ``measured`` is ``False`` when the counts could not be taken; ``reason``
    always explains a non-measurement, so ``unmeasurable`` is distinguishable
    from a genuine zero on every consumer.
    """

    points: int = 0
    operators: int = 0
    objects: int = 0
    subjects: int = 0
    sources: int = 0
    edges: int = 0
    session_id: str | None = None
    measured: bool = True
    reason: str | None = None
    #: A caller-supplied verdict for a shape the COUNTS cannot describe — a
    #: replay, a keyless capture, or a capture whose claims all folded onto
    #: existing nodes. Without it those would report ``unmeasurable``, which
    #: ``format_report`` labels a COVERAGE GAP, and ordinary dedup would then be
    #: indistinguishable from a real provenance-stamp regression.
    verdict_override: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    # ── derived ────────────────────────────────────────────────────────
    @property
    def structure(self) -> int:
        """The epistemic/entity layer: operators + objects + subjects."""
        return self.operators + self.objects + self.subjects

    def per_point(self) -> dict[str, float]:
        """Ratios per claim — the discriminating signal, not the totals.

        A big graph can hold 14k claims and still be malformed; what separates
        a healthy ingest from a broken extractor is how much structure each
        claim carries.  Rounded so a report line is stable.
        """
        if self.points <= 0:
            return {k: 0.0 for k in
                    ("operators", "objects", "subjects", "sources", "edges")}
        return {
            "operators": round(self.operators / self.points, 4),
            "objects": round(self.objects / self.points, 4),
            "subjects": round(self.subjects / self.points, 4),
            "sources": round(self.sources / self.points, 4),
            "edges": round(self.edges / self.points, 4),
        }

    def verdict(self) -> str:
        return classify(self)[0]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "points": self.points,
            "operators": self.operators,
            "objects": self.objects,
            "subjects": self.subjects,
            "sources": self.sources,
            "edges": self.edges,
            "measured": self.measured,
        }
        if self.session_id:
            out["session_id"] = self.session_id
        if self.reason:
            out["reason"] = self.reason
        return out


def classify(shape: FilingShape, *,
             thin_max_points: int = THIN_MAX_POINTS,
             no_operator_min_points: int = NO_OPERATOR_MIN_POINTS,
             sparse_min_points: int = SPARSE_MIN_POINTS,
             sparse_structure_per_point: float = SPARSE_STRUCTURE_PER_POINT,
             ) -> tuple[str, str]:
    """Return ``(verdict, reason)`` for a measured shape.

    The order of the tests IS the classification, because the shapes nest:
    nothing produced ⊂ no structure ⊂ no operator layer ⊂ sparse ⊂ structured.
    """
    if shape.verdict_override is not None:
        if shape.verdict_override not in VERDICTS:
            raise ValueError(f"{shape.verdict_override!r} is not a verdict; "
                             f"the set is {', '.join(VERDICTS)}")
        return shape.verdict_override, shape.reason or shape.verdict_override
    if not shape.measured:
        return "unmeasurable", shape.reason or "counts could not be taken"
    if shape.points <= 0 and shape.structure == 0:
        return "empty", "no claims and no structure were produced"
    if shape.structure == 0:
        # Exact, not a band: this is the failure the owner described.
        if shape.points <= thin_max_points:
            return ("thin",
                    f"{shape.points} claim(s) with no structure — too few to "
                    f"judge (<= {thin_max_points})")
        return ("points_only",
                f"{shape.points} claims and ZERO operators, objects or "
                f"subjects — the extractor emitted points only")
    if (shape.operators == 0 and shape.points >= no_operator_min_points):
        return ("no_operator_layer",
                f"{shape.points} claims, {shape.structure} entity node(s) and "
                f"ZERO operators — the claims were never wired into the "
                f"epistemic layer")
    if (shape.points >= sparse_min_points
            and (shape.structure / shape.points) < sparse_structure_per_point):
        return ("sparse",
                f"{shape.structure} structure node(s) for {shape.points} "
                f"claims (below {sparse_structure_per_point}/claim)")
    return "structured", (
        f"{shape.operators} operator(s) and {shape.structure} structure "
        f"node(s) across {shape.points} claim(s)")


def receipt_block(shape: FilingShape, **bands: Any) -> dict[str, Any]:
    """The additive ``filing`` block a capture receipt carries.

    Always present, so *"we measured and it was fine"* is distinguishable from
    *"this lane never ran the control"* — the same rule the capture receipt's
    other additive blocks follow.
    """
    verdict, reason = classify(shape, **bands)
    block: dict[str, Any] = {
        "verdict": verdict,
        "points": shape.points,
        "operators": shape.operators,
        "objects": shape.objects,
        "subjects": shape.subjects,
        "sources": shape.sources,
        "edges": shape.edges,
        "reason": reason,
        # ⛔ ALWAYS present — never only on the failure arms. A monitor that
        # branches on `measured` (the field that distinguishes "counted clean"
        # from "count could not be taken") must not KeyError on every
        # SUCCESSFUL capture, which is the KeyError class #15138's review P2-2
        # raised, moved to a different key.
        "measured": bool(shape.measured),
    }
    return block


# ── measurement ────────────────────────────────────────────────────────

def _rows(proj: Any, cypher: str, params: dict[str, Any]) -> list[list[Any]]:
    # ⛔ `query` HERE, not the handle's `_query` seam: this module runs on the
    # CAPTURE path (`_capture_session` -> `_capture_filing_block` -> `measure`),
    # and `_GuardedGraph.query` is the only verb that records the op for the
    # #3359 capture census (`record_graph_op`), applies the bulk-wipe refusal,
    # and feeds `_observe_replay_mint`. `_query`/`ro_query` carry the `=~` and
    # numeric guards but NONE of those three, so converting here would silently
    # drop 5 ops per capture (1 when nothing matched).
    return proj.g.query(cypher, params=params).result_set


def _clean_ids(ids: Iterable[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for i in ids:
        if isinstance(i, str) and i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def measure(proj: Any, ids: Iterable[Any], *,
            session_id: str | None = None) -> FilingShape:
    """Count what the ingest's produced set actually holds.

    ``ids`` are the node ids the ingest returned (minted Points + operator ids).
    Every query below is seeded by ``n.id IN $ids`` against the ``:Point(id)``
    RANGE index, so the work is bounded by ``ids`` rather than by the graph.
    See the module docstring's residual: the plan itself is not asserted.

    Never raises: a store error is returned as ``measured=False`` with the
    reason, because the caller is a receipt writer whose contract is fail-soft.
    """
    # Materialise ONCE: `ids` may be a generator, and the refusal below reports
    # how many were reported — a second pass over an exhausted generator would
    # say "none of the 0 reported id(s)" about three.
    ids = list(ids) if not isinstance(ids, (list, tuple)) else ids
    node_ids = _clean_ids(ids)
    if not node_ids:
        # ⛔ Name what happened, not "the ingest reported nothing": the caller
        # DID report ids whenever the counts differ (a non-string id is
        # dropped by `_clean_ids`), and the wrong string sends a triager to the
        # extractor. The upstream split that matters is provenance stamping
        # (`unmeasurable` at the capture seam), not this one.
        dropped = len(ids)
        return FilingShape(
            session_id=session_id, measured=False,
            reason=(f"none of the {dropped} reported id(s) are usable "
                    f"(each must be a non-empty string) — nothing could be "
                    f"looked up"))
    try:
        # The produced set, split by the canonical operator predicate — the
        # SAME one `_summarize_structure` and `ep.py` use (#943 parity): a
        # modern operator carries `is_operator`, a legacy one only `op_type`.
        rows = _rows(
            proj,
            "MATCH (n:Point) WHERE n.id IN $ids "
            "WITH collect(n) AS ns "
            "RETURN size(ns) AS total, "
            "       size([x IN ns WHERE coalesce(x.is_operator, false) = true "
            "                         OR x.op_type IS NOT NULL]) AS operators",
            {"ids": node_ids},
        )
        total, operators = (int(rows[0][0] or 0), int(rows[0][1] or 0)) if rows else (0, 0)
        if total == 0:
            return FilingShape(session_id=session_id, measured=False,
                               reason="none of the reported ids are in the graph")
        # Neighbours by label. `count(DISTINCT node)` is the membership count,
        # not a count of parallel edges — two edges to the same Object are one
        # structure node.
        objects = _count_neighbours(proj, node_ids, "Object")
        subjects = _count_neighbours(proj, node_ids, "Subject")
        sources = _count_neighbours(proj, node_ids, "Source")
        # Relationships OUT of the produced set. Outgoing only on purpose: it
        # is a stable lower bound that cannot double-count an edge whose two
        # endpoints were both produced by this ingest.
        erows = _rows(
            proj,
            "MATCH (p:Point)-[r]->(q) WHERE p.id IN $ids RETURN count(r)",
            {"ids": node_ids},
        )
        edges = int(erows[0][0] or 0) if erows else 0
    except Exception as exc:
        return FilingShape(session_id=session_id, measured=False,
                           reason=f"count failed: {type(exc).__name__}: {exc}")
    return FilingShape(
        points=total - operators,
        operators=operators,
        objects=objects,
        subjects=subjects,
        sources=sources,
        edges=edges,
        session_id=session_id,
    )


def _count_neighbours(proj: Any, node_ids: list[str], label: str) -> int:
    rows = _rows(
        proj,
        f"MATCH (p:Point)-[]-(n:{label}) WHERE p.id IN $ids "
        f"RETURN count(DISTINCT n)",
        {"ids": node_ids},
    )
    return int(rows[0][0] or 0) if rows else 0


def measure_for_session(proj: Any, session_id: str) -> FilingShape:
    """Census entry point: the shape of everything stamped ``source_session``.

    ⚠️ ``source_session`` is not indexed, so each query scans the ``:Point``
    label.  Use it from a report over a bounded window, never per request.
    """
    try:
        rows = _rows(
            proj,
            "MATCH (n:Point) WHERE n.source_session = $sid "
            "RETURN n.id",
            {"sid": session_id},
        )
        ids = [r[0] for r in rows if r and r[0]]
    except Exception as exc:
        return FilingShape(session_id=session_id, measured=False,
                           reason=f"scan failed: {type(exc).__name__}: {exc}")
    if not ids:
        return FilingShape(session_id=session_id, measured=False,
                           reason="no Point in the graph is stamped with this "
                                  "session_id (nothing was filed, or the "
                                  "session predates the provenance stamp)")
    return measure(proj, ids, session_id=session_id)


# ── reporting ──────────────────────────────────────────────────────────

def format_report(rows: list[FilingShape], *, title: str = "filing quality",
                  limit: int = 20, flag: bool = True) -> str:
    """A human report: totals, the verdict distribution, then the worst shapes.

    ⛔ A verdict distribution is NOT a health percentage — ``thin`` and
    ``empty`` are ordinary, and ``unmeasurable`` is a coverage gap, not a zero.
    The report states all three counts so none can be read as another.
    """
    measured = [r for r in rows if r.measured and r.verdict_override != "not_applicable"]
    lines: list[str] = [title, "=" * len(title)]
    if not rows:
        lines.append("no sessions measured")
        return "\n".join(lines)
    lines.append(f"sessions measured: {len(measured)} of {len(rows)}")
    counts: dict[str, int] = {v: 0 for v in VERDICTS}
    for r in rows:
        counts[classify(r)[0]] += 1
    lines.append("verdicts: " + "  ".join(
        f"{v}={counts[v]}" for v in VERDICTS if counts[v]))
    totals = {
        k: sum(getattr(r, k) for r in measured)
        for k in ("points", "operators", "objects", "subjects", "sources", "edges")
    }
    lines.append("totals: " + "  ".join(f"{k}={v}" for k, v in totals.items()))
    if totals["points"]:
        lines.append(
            f"structure per claim: "
            f"{(totals['operators'] + totals['objects'] + totals['subjects']) / totals['points']:.4f}")
    # `flag=False` for a whole-GRAPH census: there the shape is the graph, so a
    # "flagged session" list would render one anonymous row and read as a
    # population. The verdict in the header is the finding there.
    flagged = [r for r in rows
               if flag and classify(r)[0] in ("points_only", "no_operator_layer")]
    if flagged:
        flagged.sort(key=lambda r: r.points, reverse=True)
        lines.append("")
        lines.append(f"FLAGGED (points_only / no_operator_layer): {len(flagged)}")
        lines.append(f"{'session':38} {'verdict':20} pts  ops  obj  sub  src  edges")
        for r in flagged[:limit]:
            verdict, _ = classify(r)
            lines.append(
                f"{(r.session_id or '-')[:38]:38} {verdict:20} "
                f"{r.points:4d} {r.operators:4d} {r.objects:4d} "
                f"{r.subjects:4d} {r.sources:4d} {r.edges:6d}")
    not_applicable = [r for r in rows if r.verdict_override == "not_applicable"]
    if not_applicable:
        lines.append("")
        lines.append(f"NOT APPLICABLE: {len(not_applicable)} (no extraction ran, "
                     f"or nothing new landed — NOT a coverage gap)")
        for r in not_applicable[:limit]:
            lines.append(f"  {(r.session_id or '-')[:38]:38} {r.reason}")
    unmeasurable = [r for r in rows
                    if not r.measured and r.verdict_override != "not_applicable"]
    if unmeasurable:
        lines.append("")
        lines.append(f"UNMEASURABLE: {len(unmeasurable)} (coverage gap, not zero)")
        for r in unmeasurable[:limit]:
            lines.append(f"  {(r.session_id or '-')[:38]:38} {r.reason}")
    return "\n".join(lines)
