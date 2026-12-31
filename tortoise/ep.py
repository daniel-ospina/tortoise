"""EP (Expectation Propagation) belief propagation for Tortoise.

Uses Beta messages in natural parameter space. Moment projection
via Gauss-Jacobi quadrature on [0,1]². Batch I/O eliminates
FalkorDBLite SQLite concurrent-write crashes (#6761).

See: tortoise/research/reflection-agentic-systems/ep-implementation-plan.md

Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism
are patent pending (patent application filed).
"""
from __future__ import annotations  # noqa: I001

import logging
import math
import random
import re
import time
from dataclasses import dataclass

from .concept_cache import _ro_query
from .ep_visibility import (
    claims_with_hidden_incident_edges,
    claims_with_visible_nands,
    is_id_visible,
    resolve_visible_ids,
)
from .exceptions import UnaddressableClaimError
from .projection import _declares_apply_first_write_lane
from .quadrature import (
    tilted_beta_mean,
    tilted_beta_moments,
    moments_to_beta,
    phi_nand,
    phi_impl,
    phi_coherence,
)
from . import claim_class
from .residency import (
    COVERAGE_PARTIAL,
    DEGRADED_INSUFFICIENT_GRAPH,
    DEGRADED_TRUNCATED_BOUNDARY,
    EP_BOUNDARY_REFUSAL_HOPS,
    RESIDENCY_NOT_HOT,
    ResidencyDeclaration,
    ep_boundary_degradation,
    read_declaration,
    residency_enabled,
)
from .live import (
    EPISTEMIC_LABELS,
    _live_only,
    _terminal_excluded,
    direction_flows,
    ending_axes,
    epistemic_disjunction,
    epistemic_identity,
    epistemic_label_queries,
    is_definitional_measurement_predicate as _is_definitional_measurement_predicate,
)

logger = logging.getLogger(__name__)

# ── The closed mechanism set (#12067, ONTOLOGY §8) ─────────────────────────
# ONE declaration, read by the factor update: the epistemic mechanism IS the
# operator's `op_type`, and each mechanism carries a DIFFERENT potential.
# The set is closed and a pair carries at most one — `create_operator` refuses
# a second mechanism over an existing pair (`sdk.py`, the closed-set gate).
# Adding a fourth behaviour here without an entry there is how a mechanism
# becomes inert (#8169: a relation that matched nowhere on the message path).
_MECHANISM_POTENTIALS = {
    "IMPL": phi_impl,           # support     — evidence transfer (difference)
    "NAND": phi_nand,           # attack      — contradiction (product)
    "coherence": phi_coherence,  # coherence   — necessary condition (one corner)
}

#: The mechanism values `op_type` may carry. Derived from the potential map so a
#: mechanism cannot exist in one place and not the other.
MECHANISM_VALUES = frozenset(_MECHANISM_POTENTIALS)

#: Mechanism → the REL TYPE it is STORED as. Two of the three mechanisms reuse an
#: existing edge type: the message slots (`r.msg_alpha`/`r.msg_beta`) live on the
#: EDGE, and the edge a
#: `coherence` operator writes is `:IMPL` (`sdk.create_operator` maps it, and
#: `projection/edges.py`'s fold replays the same mapping). Passing the MECHANISM
#: into a Cypher `[r:{rel}]` pattern — which is what this file did while
#: `op_type` and rel type happened to be equal — matches nothing for the third
#: mechanism: the message read back as (0, 0), the flush wrote 0 rows, and the
#: mechanism priced a belief while never persisting the evidence for it (#12067
#: review, P0). ⛔ THIS is the declaration; every write/replay site must READ it
#: rather than restate it — `projection/edges.py`, `projection/__init__`'s
#: graph-only snapshot, `sdk.create_operator`'s edge writer, `commit_ops`'
#: idempotency probe, `record_projection`'s replay map and
#: `tools/pack_relation_census.py` all read it today. A new site that spells the
#: mapping by hand is a defect even when it happens to be right:
#: ⛔ THREE sites were wrong for the third mechanism when they spelled it
#: themselves (two P0s and a P1 that made an absorbed leg inert) — the reason the
#: reads above exist.
MECHANISM_REL_TYPES: dict[str, str] = {
    "IMPL": "IMPL",
    "NAND": "NAND",
    "coherence": "IMPL",
}


def mechanism_rel_type(op_type: str | None) -> str:
    """The REL TYPE a mechanism is stored as (an unknown mechanism keeps its own
    spelling: the historical fallback is IMPL's potential, and a legacy op_type
    that reached a factor was stored under its own name; a missing ``op_type``
    on an admitted ``is_operator=true`` node defaults to ``IMPL``)."""
    if op_type is None:
        return "IMPL"
    return MECHANISM_REL_TYPES.get(op_type, op_type)


#: Only epistemic factor edges carry EP belief messages; SKOS taxonomy edges are
#: unconditionally EP-inert (#15781).
EP_TRAVERSAL_RELS: frozenset[str] = frozenset({"IMPL", "NAND"})
SKOS_INERT_RELS: frozenset[str] = frozenset({"BROADER", "RELATED", "EXACT_MATCH", "TAGGED"})
_EP_REL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")


def _validate_ep_rel(rel_type: str) -> str:
    """Validate an EP relationship type before Cypher interpolation (#15781, #15782, #16039).

    Enforces a bare Cypher identifier allowlist (``^[A-Za-z_][A-Za-z0-9_]*$``)
    so malformed or injectable ``op_type`` values fail cleanly with ``ValueError``
    rather than producing Cypher syntax errors, AND refuses SKOS taxonomy edges.

    ⛔ This is NOT a closed allowlist over ``EP_TRAVERSAL_RELS``, and the difference is
    load-bearing: ``mechanism_rel_type`` deliberately KEEPS an unknown ``op_type``'s
    own spelling (the historical IMPL-potential fallback at
    ``_MECHANISM_POTENTIALS.get(op_type, phi_impl)``, and its own docstring says so),
    and ``_affected_factors`` admits any ``op.op_type IS NOT NULL`` node as a factor.
    A guard written as "anything outside {IMPL, NAND} is refused" therefore raised
    ``ValueError`` on the read path of every legacy operator whose ``op_type`` is
    outside the closed mechanism set — a graph that propagates today would stop
    propagating (#16015 review P1).

    SKOS inertness is structural either way (Batch 1 matches only ``:IMPL|NAND``, and
    ``_compute_confidence`` passes ``rel_filter="IMPL|NAND"``); what is refused here is
    the distinct mistake of asking EP to STORE a belief message on a taxonomy edge.
    """
    if not isinstance(rel_type, str) or not _EP_REL_IDENTIFIER_RE.match(rel_type):
        raise ValueError(
            f"EP refuses invalid relation type {rel_type!r}: must be a bare Cypher "
            "identifier matching ^[A-Za-z_][A-Za-z0-9_]*$"
        )
    if rel_type in SKOS_INERT_RELS:
        raise ValueError(
            f"EP refuses the SKOS-inert relation type {rel_type!r}: BROADER/RELATED/"
            "EXACT_MATCH/TAGGED are taxonomy edges, never epistemic factors"
        )
    return rel_type


# ── EP truncation boundary (#16801, SEARCH-ARCHITECTURE §7) ──────────────


@dataclass(frozen=True)
class EPBoundaryInspection:
    """Result of inspecting one claim against a partial-residency boundary.

    ``degradation`` is ``None`` on a complete graph, otherwise one of
    :data:`residency.EP_BOUNDARY_DEGRADATIONS`. ``min_truncation_hop`` is the
    smallest hop at which a truncated/evicted/non-resident node was observed
    (``0`` = the target claim itself; ``None`` = no truncation found inside the
    inspected radius, which on a partial declaration is still a distant
    boundary).
    """

    degradation: str | None
    min_truncation_hop: int | None
    declaration: ResidencyDeclaration
    claim_id: str
    claim_present: bool
    #: True when the hop that set ``min_truncation_hop`` failed in the ENGINE
    #: (a refused/timed-out read) rather than observing a non-resident node.
    hop_failure: bool = False


#: Sentinel for ``TortoiseEP.compute_confidence(_boundary_inspection=…)``:
#: ``None`` is a legitimate value (no boundary — flag off or complete graph),
#: so it cannot double as "not supplied".
_BOUNDARY_INSPECTION_UNSET: object = object()


#: Optional per-node markers a partial-residency writer may stamp on a node
#: that is present but not usable (the authoritative signal is the ``:Meta``
#: declaration + its enumerated ``hot_keys``; these cover stub/dangling
#: materialisation markers without inventing a second declaration).
#: ⚠️ No writer in this tree stamps them today (`cache_evictor` deletes with a
#: bare ``DETACH DELETE``), so this is a CONTRACT for a stamping writer, not a
#: signal the current eviction path produces.
def _ep_node_boundary_marker(var: str) -> str:
    return (
        f"({var}.evicted = true OR {var}.truncated = true "
        f"OR {var}.materialized = false OR {var}.residency = 'not-hot')"
    )


def _ep_labels_of_row(raw) -> tuple[str, ...]:
    """Resolve the epistemic labels a ``labels(node)`` column carries.

    ALL of them, in :data:`EPISTEMIC_LABELS` order — a ``:Point:Object`` node
    is declared hot under EITHER coordinate, so keeping only the first would
    over-refuse it (#16808 review, P3).
    """
    if isinstance(raw, str):
        labels = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        labels = [str(x) for x in raw]
    else:
        return ()
    return tuple(cand for cand in EPISTEMIC_LABELS if cand in labels)


def _ep_declared_key_hot(
    declaration: ResidencyDeclaration,
    labels: str | tuple[str, ...],
    node_id: str,
) -> bool | None:
    """Is ``node_id`` inside the declared hot set?

    ``None`` for an UNENUMERATED partial declaration (``hot_keys`` empty/absent,
    as the eviction passes write) — it makes no per-key claim and cannot mark a
    node non-resident on its own. ``False`` when an enumerated hot set omits the
    node; ``True`` when it covers it (bare id, ``Label:id``, or a scoped
    ``scope:Label:id`` coordinate) under ANY of the node's epistemic labels.
    """
    if not declaration.partial:
        return True
    keys = declaration.hot_keys
    if not keys:
        return None
    if isinstance(labels, str):
        labels = (labels,)
    if node_id in keys:
        return True
    for label in labels:
        if f"{label}:{node_id}" in keys:
            return True
        suffix = f":{label}:{node_id}"
        if any(k.endswith(suffix) for k in keys):
            return True
    return False


def _ep_inspect_target(
    graph, claim_id: str,
) -> tuple[tuple[str, ...] | None, bool]:
    """Return ``(labels, boundary_marker)`` for the target claim, or ``(None, False)``."""
    q = _ro_query(graph)
    for label in EPISTEMIC_LABELS:
        rows = q(
            f"MATCH (n:{label} {{id:$id}}) "
            "RETURN n.id, labels(n), " + _ep_node_boundary_marker("n"),
            params={"id": claim_id},
        ).result_set
        if rows:
            row = rows[0]
            labels = _ep_labels_of_row(row[1]) or (label,)
            marked = bool(row[2]) if len(row) > 2 else False
            return labels, marked
    return None, False


def _ep_inspect_neighbors(
    graph, frontier_labels: dict[str, tuple[str, ...]],
) -> dict[str, tuple[tuple[str, ...], bool]]:
    """One claim-hop of the EP dependency closure from ``frontier_labels``.

    Mirrors ``_affected_claims`` / ``_window_closure``: operator-mediated
    bridges are one claim-hop (operator INPUTS only, typed ``IMPL|NAND`` and
    directed; operators are transparent bridges), plus operator-less direct
    ``IMPL|NAND`` edges. Draft/terminal bridges are excluded by ``_live_only``,
    and — exactly as EP's own closure does — a bridge carried by a
    DEFINITIONAL MEASUREMENT predicate (``measuredBy`` / ``hasTarget``) is NOT
    an EP factor and does not move confidence, so it is skipped on both arms
    (#16808 review, P2: walking it would refuse a claim whose real EP closure
    is intact).
    """
    q = _ro_query(graph)
    found: dict[str, tuple[tuple[str, ...], bool]] = {}
    by_label: dict[str, list[str]] = {}
    for nid, labels in frontier_labels.items():
        for label in labels:
            by_label.setdefault(label, []).append(nid)
    for label, ids in by_label.items():
        # Operator-less direct edges between claims.
        rows = q(
            f"MATCH (a:{label})-[r:IMPL|NAND]-(b) "
            "WHERE a.id IN $ids AND b.id <> a.id "
            f"AND {epistemic_disjunction('b')} "
            "AND (a.is_operator IS NULL OR a.is_operator = false) "
            "AND a.op_type IS NULL "
            "AND (b.is_operator IS NULL OR b.is_operator = false) "
            "AND b.op_type IS NULL "
            f"AND {_live_only('a.status')} AND {_live_only('b.status')} "
            "RETURN DISTINCT b.id, labels(b), "
            + _ep_node_boundary_marker("b") + ", r.label",
            params={"ids": ids},
        ).result_set
        for row in rows:
            if _is_definitional_measurement_predicate(
                    row[3] if len(row) > 3 else None):
                continue
            nlabels = _ep_labels_of_row(row[1])
            if row and nlabels:
                found.setdefault(
                    row[0],
                    (nlabels, bool(row[2]) if len(row) > 2 else False))
        # Operator-mediated bridge (one claim-hop).
        rows = q(
            f"MATCH (n:{label}) WHERE n.id IN $ids "
            "WITH * "
            "MATCH (n)<-[r:IMPL|NAND]-(op:Point)-[r2:IMPL|NAND]->(m) "
            "WHERE m.id <> n.id "
            f"AND {epistemic_disjunction('m')} "
            "AND (m.is_operator IS NULL OR m.is_operator = false) "
            "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
            f"AND {_live_only('op.status')} AND {_live_only('m.status')} "
            "RETURN DISTINCT m.id, labels(m), "
            + _ep_node_boundary_marker("m") + ", op.label",
            params={"ids": ids},
        ).result_set
        for row in rows:
            if _is_definitional_measurement_predicate(
                    row[3] if len(row) > 3 else None):
                continue
            nlabels = _ep_labels_of_row(row[1])
            if row and nlabels:
                found.setdefault(
                    row[0],
                    (nlabels, bool(row[2]) if len(row) > 2 else False))
    return found


def inspect_ep_truncation_boundary(
    graph,
    claim_id: str,
    *,
    max_hops: int | None = None,
    declaration: ResidencyDeclaration | None = None,
) -> EPBoundaryInspection | None:
    """Inspect ``claim_id``'s EP closure against a partial residency declaration.

    Returns ``None`` on a complete (or absent/unreadable) declaration — the
    graph holds everything, so there is no boundary and callers change nothing.

    Under a ``partial`` declaration the walk starts at the claim (hop ``0``) and
    expands at least ``EP_BOUNDARY_REFUSAL_HOPS`` (2) claim-hops (or
    ``max_hops`` when larger) along EP dependency edges, reusing the repo's
    traversal predicates. A truncation at hop ``<= 2`` is
    ``insufficient_graph`` (refuse); a distant boundary (``> 2``) or an
    unenumerated partial declaration with an intact 2-hop closure is
    ``truncated_boundary`` (return degraded). Truncation signals, in order:

    * the target claim is absent from the graph (hop ``0``);
    * a node in the closure is absent from an enumerated declaration's
      ``hot_keys`` (the ``Label:id`` / scoped coordinate a cache projection
      writes);
    * a node carries an optional per-node boundary marker (``evicted`` /
      ``truncated`` / ``materialized=false`` / ``residency='not-hot'``);
    * a hop query the ENGINE refused or timed out on (a ``ResponseError``) at
      that hop. ⛔ Only that class is a boundary signal: any other exception is
      a bug in this module or its caller and PROPAGATES rather than being
      laundered into an ``insufficient_graph`` verdict (#16808 review, P3).

    ⚠️ **Declared residual — what this walk cannot see.** `cache_evictor`
    deletes with a bare ``DETACH DELETE`` and writes no marker, so an evicted
    DEPENDENCY at hop 1/2 leaves no node and no edge to walk: the closure simply
    looks intact and the read is classified ``truncated_boundary`` (a degraded
    return), never refused. The refusal IS delivered for an evicted TARGET
    (hop ``0``), for a closure node outside an ENUMERATED ``hot_keys`` set (the
    `cache_projection.declaration_for` / record-projection shape), for a node a
    stamping writer marked, and for an engine hop failure. Making a hop-1/2
    eviction observable needs a write-path tombstone on the surviving
    neighbours — and a way to CLEAR it on rehydration, or it would refuse that
    claim forever; that is a separate change and is not claimed here.
    """
    if declaration is None:
        # residency.py's contract: with the marker DISARMED the read path never
        # issues the declaration query at all, so a default deployment is
        # byte-identical and pays no query (#16808 review, P2).
        if not residency_enabled():
            return None
        try:
            declaration = read_declaration(graph)
        except Exception:
            return None
    if declaration is None or declaration.coverage != COVERAGE_PARTIAL:
        return None
    limit = max(
        EP_BOUNDARY_REFUSAL_HOPS,
        max_hops if max_hops is not None else EP_BOUNDARY_REFUSAL_HOPS,
    )

    # Hop 0: the target claim itself.
    try:
        labels, marked = _ep_inspect_target(graph, claim_id)
    except _ResponseError:
        return EPBoundaryInspection(
            degradation=ep_boundary_degradation(
                declaration, min_truncation_hop=0),
            min_truncation_hop=0,
            declaration=declaration,
            claim_id=claim_id,
            claim_present=False,
            hop_failure=True,
        )
    if labels is None:
        return EPBoundaryInspection(
            degradation=ep_boundary_degradation(
                declaration, min_truncation_hop=0),
            min_truncation_hop=0,
            declaration=declaration,
            claim_id=claim_id,
            claim_present=False,
        )
    covered = _ep_declared_key_hot(declaration, labels, claim_id)
    if marked or covered is False:
        return EPBoundaryInspection(
            degradation=ep_boundary_degradation(
                declaration, min_truncation_hop=0),
            min_truncation_hop=0,
            declaration=declaration,
            claim_id=claim_id,
            claim_present=True,
        )

    visited: dict[str, tuple[str, ...]] = {claim_id: labels}
    frontier: dict[str, tuple[str, ...]] = {claim_id: labels}
    min_hop: int | None = None
    hop_failure = False
    for hop in range(1, limit + 1):
        if not frontier:
            break
        try:
            neighbors = _ep_inspect_neighbors(graph, frontier)
        except _ResponseError:
            # The engine refused/timed out on this hop: its boundary is here.
            min_hop = hop
            hop_failure = True
            break
        next_frontier: dict[str, tuple[str, ...]] = {}
        for nid, (nlabels, nmarked) in neighbors.items():
            if nid in visited:
                continue
            visited[nid] = nlabels
            ncovered = _ep_declared_key_hot(declaration, nlabels, nid)
            if nmarked or ncovered is False:
                min_hop = hop
                break
            next_frontier[nid] = nlabels
        if min_hop is not None:
            break
        frontier = next_frontier

    return EPBoundaryInspection(
        degradation=ep_boundary_degradation(
            declaration, min_truncation_hop=min_hop),
        min_truncation_hop=min_hop,
        declaration=declaration,
        claim_id=claim_id,
        claim_present=True,
        hop_failure=hop_failure,
    )


def ep_boundary_refusal(
    claim_id: str, inspection: EPBoundaryInspection,
) -> dict:
    """The refused-confidence payload for a near-boundary claim (§7)."""
    where = (
        f"a hop read failed at hop {inspection.min_truncation_hop}"
        if inspection.hop_failure
        else f"min_truncation_hop={inspection.min_truncation_hop}"
    )
    reason = (
        f"insufficient_graph: claim {claim_id!r} is within "
        f"{EP_BOUNDARY_REFUSAL_HOPS} hop(s) of a truncated EP boundary "
        f"({where}); the resident "
        "graph cannot support this claim under a partial residency declaration"
    )
    return {
        "confidence": None,
        "mean": None,
        "variance": None,
        "alpha": None,
        "beta": None,
        "effective_n": 0,
        "degraded": DEGRADED_INSUFFICIENT_GRAPH,
        "residency": RESIDENCY_NOT_HOT,
        "reason": reason,
        "error": reason,
    }


# ── Degeneration-guard thresholds (#395, Phase-3 profiling pinned) ──
# A max_hops=None closure must not expand unboundedly on the interactive
# path. Two bounds, aligned with the 200-operator precedent (analyze.py):
#   A. affected ≈ full graph: collected >= fraction of the graph's CLAIMS
#      (claims-only count — `affected` holds claim ids; comparing against
#      all Points would fire on operator-sparse graphs while the component
#      is still far from fully collected, PR #1273)
#      -> the "local" run is degenerate (whole-graph EP); stop expanding.
#   B. per-hop frontier growth: one hop producing > cap new claims while
#      the graph is already large -> explosive-blowup risk; stop expanding.
# Guard B is gated on graph size (combined bound, P3 note): a legitimately
# dense 10-50 claim zone through a hub operator in a small graph must stay
# EXACT (a real closure is never truncated).
_EP_GUARD_FULL_GRAPH_FRACTION = 0.5
_EP_GUARD_FRONTIER_CAP = 200
_EP_GUARD_MIN_GRAPH_CLAIMS = 500

# ── The id-anchor barrier (#6211) ──
# Every EP query that walks an id SET anchors it as `MATCH (n:Label) WHERE
# n.id IN $ids ...`. That reads as an index read, and FalkorDB does plan the
# bare form as `Node By Index Scan` — but when the statement CONTINUES into an
# expanding traversal the planner can anchor the TRAVERSAL instead, and
# `n.id IN $ids` degrades to a per-record FILTER. It is not a blanket rule:
# which sites lose the anchor is data- and shape-dependent (measured per site in
# `docs/capacity.md` §7 — at the BFS undirected sweep below, the traversal is
# already index-anchored and the barrier only guards #6976; at the bridge hop it
# is the whole difference), so the invariant is the plan assertion in
# `tests/test_6211_ep_anchor.py`, not a syntactic rule.
# Measured on a 23,354-node /
# 160,000-edge graph (`GRAPH.PROFILE`, falkordb-server 4.20.6), two-hop bridge
# at a 30-id frontier:
#
#   shipped   Node By Label Scan (op:Point) 23,353 -> 160,000 -> 1,280,000
#             records, 1.15 s          (n.id IN $ids applied to all 1.28 M)
#   + barrier Node By Index Scan (n:Point) 30 -> 1,445 records, 0.009 s
#
# Same rows, same order of magnitude of work as the frontier — not the graph.
# The cost therefore tracked GRAPH size, which is why the query dies on a few
# thousand points, why narrowing the seeds never helped (#6211), and why the
# eager `_live_neighbors_many` was the FIRST query to abort.
#
# The barrier is `WITH *`, NOT `WITH <var>`: `WITH <var>` drops any other
# in-scope variable a later clause still needs (measured on 4.20.4 and 6.0.1,
# see `cypher_guard._predicate_drop_barrier`, #7162), and `WITH *` anchors the
# plan identically (measured: 0.0099 s vs 0.0087 s at a 30-id frontier).
# It is the SAME shape that normaliser inserts for engine 6.0.0, where the
# missing barrier does not merely cost time — it drops the predicate and
# returns other nodes' rows (#6976).
#
# ⛔ THE BARRIER MUST BE A LITERAL AT THE SITE, NOT THIS CONSTANT.
# The static rail in `tests/test_relationships_bounded.py` scans the AST and
# flattens an `ast.Name` to a runtime fragment, so it cannot resolve this
# constant's value — a site that writes `+ _EP_ANCHOR_BARRIER +` reads as
# UNBARRED to the rail and reds it, while the barrier is genuinely present at
# runtime. Measured both ways: a literal `"WITH * "` at the offending position
# is accepted, and a module constant whose value is a perfectly valid barrier is
# still reported. So a hop that the rail flags spells `"WITH * "` out inline;
# the value is deliberately the SAME as this constant, because `WITH *` (not
# `WITH <var>`) is the measured fix for the engine predicate drop — `WITH <var>`
# drops variables bound before the predicate and fails with `'a' not defined`
# (measured on 4.20.4 and 6.0.1, see `cypher_guard._predicate_drop_barrier`).
_EP_ANCHOR_BARRIER = "WITH * "

#: Declared definitional measurement predicates (ONTOLOGY §8, goal-measurement
#: spine). Their filtering reads the shared declaration in ``live.py`` —
#: ``is_definitional_measurement_predicate`` is imported below so this module and
#: the anchors selector (``analyze.py``) cannot drift.


def _non_operator(var: str) -> str:
    """The absence-or-false non-operator predicate for a Cypher variable.

    #9269: an operator-shaped node is not a CLAIM. EP's factor-INPUT arms (the
    ``(o)-[:IMPL|NAND]->(c)`` selection and the two operator-mediated
    affected-set hops) used to carry NO non-operator filter, so a node with
    ``is_operator = true`` — or any out-of-contract spelling the calibration
    gate's identical predicate does not match, e.g. the STRING ``'false'`` —
    was consumed as a factor input and STAMPED with a posterior while the
    #9063 gate saw nothing to demand a prior of (the #7478 class: an
    uncalibrated EP run stamping a belief).

    The form is ABSENCE-OR-FALSE, deliberately, and it is the SAME predicate
    the gate's universe uses (``sdk._uncalibrated_ep_participants``), so the
    two cannot disagree about who participates:

    * ``is_operator`` ABSENT — a legacy plain Point (#3139/#3154) is a CLAIM
      and stays admitted.
    * ``is_operator = false`` — the modern plain Point AND the hybrid
      ``create_point(op_type=...)`` shape (``is_operator = false`` WITH
      ``op_type``) are CLAIMS and stay admitted. Adding an ``op_type IS NULL``
      conjunct here (as the direct-edge arms carry) would exclude the hybrid
      and REMOVE coverage the audit already had — a fail-open, the one
      direction this filter must never move.
    * ``is_operator = true`` — an operator. Excluded.
    * any other value (the string ``'false'``, a numeric ``1``) — outside
      ``is_operator = true`` AND unequal to the boolean ``false``, so it was
      consumed but never demanded. Excluded here for the same reason: the
      gate's predicate does not match it, so admitting it is a stamp with no
      prior.

    ⛔ WHERE IT APPLIES, precisely: the OPERATOR-MEDIATED selections — the two
    operator-input arms of ``_affected_claims``, ``_live_neighbors_many`` and
    ``_affected_factors`` Batch 2. The operator-less DIRECT-EDGE arms keep their
    own, STRICTER spelling (``_non_op`` in ``_affected_factors`` Batch 3, plus the
    inline copies in the direct-edge hops): this predicate AND ``op_type IS
    NULL``, because a direct IMPL/NAND edge is a factor between two PLAIN points
    (#888 W5) and a hybrid is not one. The two are deliberately NOT unified, and
    that is also why the gate still DEMANDS a prior of the hybrid the direct-edge
    arms exclude — see ``sdk._uncalibrated_ep_participants``.

    Cypher-side at the AFFECTED-SET arms (a hop returns only ids, so there is no
    information to lose), and deliberately NOT at Batch 2: that arm must SEE an
    operator-shaped input to know an idx-0 SOURCE was stripped, or the first
    surviving target gets renumbered into the source slot — see Batch 2's note.
    """
    return f"({var}.is_operator IS NULL OR {var}.is_operator = false)"


try:  # redis-py is a hard dependency of the graph lane; guard anyway (#6211)
    from redis.exceptions import RedisError as _RedisError
    from redis.exceptions import ResponseError as _ResponseError
except Exception:  # pragma: no cover - import-environment guard
    class _ResponseError(Exception):  # type: ignore[no-redef]
        """Stand-in when redis-py is unavailable (nothing to catch)."""

    class _RedisError(Exception):  # type: ignore[no-redef]
        """Stand-in when redis-py is unavailable (nothing to catch)."""


#: A hop whose query the graph engine ABORTED on its own timeout. Matching on
#: the message is the only signal the engine gives: FalkorDB reports a timeout
#: as a generic ``ResponseError: Query timed out`` (measured, TIMEOUT=1000 on
#: falkordb/falkordb:latest), indistinguishable from a syntax/permission error
#: except by text. Wrapped narrowly on purpose — see
#: :meth:`TortoiseEP._hop_query` for why a non-timeout ``ResponseError`` is
#: re-raised untouched.
_QUERY_TIMEOUT_RE = re.compile(r"query\s+timed\s+out|query\s+timeout",
                               re.IGNORECASE)


def _input_status_label(status, ending: tuple[str, ...]) -> str:
    """The skipped-factor DISPLAY for one operator input (#992, #13450).

    The status word alone was the whole display, so a node ended on another axis
    printed exactly like a live one: ``live`` for an ``isClosed`` input and for
    a ``terminal``-slot input. The ``outdated`` flag was the first axis to be
    named here (``live(outdated)``) because a flag-dead Point keeps its status
    word; #13450's position axis is the second, and both come from the SAME
    ``live.ending_axes`` answer the participation test reads — never a re-test.

    ``status`` is reported verbatim (it IS the word axis's own name, and a
    terminal word is the whole answer); every OTHER axis is appended in
    parentheses, in ``ending_axes`` order, so ``superseded`` reads plainly and
    ``live(isClosed)``/``live(pipelineSlot)`` name what actually ended the input.

    ⛔ The mark is the AXIS NAME ``ending_axes`` emits (``isClosed``), not the
    prose word for the concept: a docstring naming ``live(closed)`` would point a
    later lane at a string no code path produces, and "aligning" the code to it
    would silently break the display this function's tests pin.
    """
    base = status or "live"
    marks = [axis for axis in ending if axis != "status"]
    return f"{base}({'+'.join(marks)})" if marks else base


class EPSubgraphHopError(_ResponseError):
    """A hop of the affected-claim BFS could not complete (#6211).

    WHY THIS EXISTS. At the graph's own scale the hop query is the part of an
    EP pass that dies. Measured on a 3,353-claim / 160,000-edge graph: the
    two-hop bridge ``MATCH (n)<-[r]-(op:Point)-[r2]->(m) WHERE n.id IN $ids``
    takes 2.7 s on a second-hop frontier, so on an engine with the 1,000 ms
    default query timeout the pass aborts after 1.1 s with
    ``redis.exceptions.ResponseError: Query timed out`` — a bare, hop-less
    error that escapes ``compute_confidence`` and tells the caller nothing
    about WHERE the pass stopped. A caller could not even distinguish "this
    graph is too big for one hop" from "this query was malformed".

    This class carries the hop identity so the failure is *addressable*: a
    caller can bound the hop (smaller seeds / fewer hops), report which hop
    was unaffordable, or retry that hop alone. The attributes are delivered on
    the exception an SDK caller catches; the MCP/HTTP wire path flattens
    exceptions to a prose error payload (``mcp_server._safe``), so a hosted
    caller still reads the hop out of the message until that channel gets a
    structured arm (tracked on #6211), and the ``recovery`` sentence in the
    message is written to be actionable on its own.

    COMPATIBILITY. It subclasses ``redis.exceptions.ResponseError`` (the
    exception the engine actually raised), so every existing
    ``except ResponseError:`` clause — including the retry classifier in
    ``tortoise/retry.py`` — keeps catching it exactly as before. This is an
    additive typing, not a changed contract.

    Attributes:
        hop:           BFS hop index within this ``_affected_claims`` call:
                       ``0`` is the SEED phase (the same two-hop pattern and
                       the seed-set sweeps, run BEFORE the loop — so they are
                       usually the first queries that can die), and
                       ``1..max_hops`` are the loop's hops. ``None`` for a
                       PASS-LEVEL query: one that walks the finished affected
                       set rather than a hop frontier (factor extraction, the
                       epoch read, the degeneration guard's claim count), so
                       no hop index exists to name.
        phase:         which query failed — ``"seed_lookup"`` /
                       ``"seed_operators"`` / ``"seed_direct_edge"`` /
                       ``"seed_neighbourhood"`` (hop 0: the seed phase);
                       ``"operator_bridge"`` (the operator-mediated two-hop
                       pattern) or ``"direct_edge"`` (the operator-less
                       IMPL|NAND hop) for the BFS loop's hops; and
                       ``"factor_extraction"`` / ``"draft_filter"`` /
                       ``"claim_count"`` / ``"ep_epoch"`` / ``"cache_load"`` /
                       ``"cache_flush"`` / ``"evidence_prewrite"`` for
                       pass-level queries.

                       A pass reads and writes the WHOLE affected set, not just
                       its frontier: `_load_cache` sweeps 20 statements over it,
                       `_flush_cache` writes it back, and `run` pre-writes the
                       evidence priors over it. Every one of those is typed
                       too — they are the largest queries of a pass, so an
                       untyped one would keep the issue's symptom (a bare,
                       hop-less ``Query timed out``) reachable on the biggest
                       statement the pass makes.
        frontier_size: how many claim ids the failed query was scoped to.
                       For a hop this is the frontier being expanded FROM —
                       the quantity that drives the hop's cost, so the number
                       an operator needs to bound the pass. ``None`` for a
                       query with no id set (the epoch read).
        elapsed_s:     wall time the failed query consumed before the engine
                       aborted it (``None`` when unknown).
    """

    def __init__(self, *, hop: int | None, phase: str,
                 frontier_size: int | None,
                 elapsed_s: float | None = None, detail: str = "") -> None:
        self.hop = hop
        self.phase = phase
        self.frontier_size = frontier_size
        self.elapsed_s = elapsed_s
        self.detail = detail
        took = "" if elapsed_s is None else f" after {elapsed_s:.2f}s"
        if hop is None:
            if frontier_size is None:
                subject = f"EP pass-level query ({phase}) could not complete{took}"
            else:
                subject = (
                    f"EP pass-level query ({phase}) could not complete{took} "
                    f"over the {frontier_size}-claim affected set"
                )
        else:
            subject = (
                f"EP affected-subgraph BFS: hop {hop} ({phase}) could not "
                f"complete{took} over a {frontier_size}-claim frontier"
            )
        message = (
            f"{subject} — the graph engine aborted the query (query timed "
            f"out). {_recovery_sentence(phase)}"
        )
        if detail:
            message = f"{message} [engine: {detail}]"
        super().__init__(message)


def _recovery_sentence(phase: str) -> str:
    """The remedy for a timed-out pass query, told per phase (#6211).

    A remedy that cannot affect the failing query is worse than none: on the
    epoch read and the claim count, narrowing the pass' seeds or ``max_hops``
    does NOT make the query cheaper, so pointing an operator at those knobs
    sends them to tune something unrelated. The cache phases are separated for
    the same reason — a load failure means the pass never started, a flush
    failure means the posteriors were dropped.
    """
    if phase in ("claim_count", "ep_epoch"):
        return (
            "This query is not hop-scoped — narrowing the pass (fewer seeds or "
            "fewer max_hops) cannot make it cheaper. Raise the engine's query "
            "TIMEOUT (the graph is large enough that a whole-graph read no "
            "longer fits it); on the flush path the epoch re-read rejects the "
            "write-back, so THIS RUN'S POSTERIORS WERE NOT PERSISTED."
        )
    if phase in ("scenario_participants", "scenario_boundary"):
        # `scenario()` takes `scope`, `max_iter`, `tol` and `seed` — there are no
        # seeds or `max_hops` to narrow, so the generic remedy would send the
        # caller to a knob that cannot make THIS query cheaper.
        return (
            "A scenario's queries are scoped by the caller, not hop-expanded, so "
            "there are no seeds or max_hops to narrow. Shrink the `scope` you "
            "passed, or raise the engine's query TIMEOUT. Nothing was written: "
            "this arm persists no posterior, message or dirty flag."
        )
    if phase == "cache_load":
        return (
            "The pass could not load the affected set it had selected, so it "
            "never ran: narrow the pass (fewer seeds or fewer max_hops) or "
            "raise the engine's query TIMEOUT."
        )
    if phase == "cache_flush":
        return (
            "THIS RUN'S POSTERIORS WERE NOT PERSISTED: raise the engine's "
            "query TIMEOUT, or narrow the pass so the write-back spans fewer "
            "rows."
        )
    return (
        "The affected-claim expansion is incomplete: narrow the pass (fewer "
        "seeds or fewer max_hops) or raise the engine's query TIMEOUT."
    )


def _is_query_timeout(exc: BaseException) -> bool:
    """True when *exc* is the engine's own query-timeout abort."""
    return isinstance(exc, _RedisError) and bool(
        _QUERY_TIMEOUT_RE.search(str(exc)))


class TortoiseEP:
    """EP belief propagation on Tortoise factor graphs.

    Operates on the FalkorProjection's graph. Uses batch I/O:
    loads all affected data into Python dicts at the start of each
    iteration, computes factor updates in Python, flushes writes at end.

    Parameters:
        projection: FalkorProjection instance (provides .g and ._neighbors)
        damping: message damping factor, 0 < λ ≤ 1
        n_quad: Gauss-Jacobi points per dimension (8 = ≤0.8% error at
            w=100, <0.03% at w=50; n_quad=16 recovers to machine-like
            precision across all w ≤ 100)
        max_iter: hard cap on EP outer iterations
        tol: convergence threshold (max relative change in α,β)
        emit: OPTIONAL journal emitter (#2884 D3) — called as
            ``emit("ConfidenceChanged", id=<id>, **props)`` once per belief
            value actually committed to the graph (never per iteration).
            ``None`` (the default) means the graph-only lane: no journaling,
            byte-identical to the pre-#2884 behaviour. The projection is
            never mutated by this parameter.
    """

    def __init__(self, projection, *, damping=0.5, n_quad=8,
                 max_iter=50, tol=1e-6, evidence=None, emit=None):
        self.proj = projection
        self.g = projection.g
        # #2884 D3: the durability-journal seam. A plain callable (the SDK
        # passes ``_emit_event``) so this module never imports sdk.py; the
        # `or None` coerces a falsy emitter to the no-journal lane.
        self._emit = emit or None
        self.damping = damping
        self.n_quad = n_quad
        self.max_iter = max_iter
        self.tol = tol
        # Fixed evidence priors: {claim_id: (alpha, beta)}
        self._evidence = dict(evidence) if evidence else {}
        # #395 (delta C): run-set diagnostics, stashed by run() for write-back
        # consistency. _last_affected = the affected-claim set of the most
        # recent run (== the set _load_cache/_flush_cache covered); reset at
        # run entry, assigned BEFORE the early returns so a vacuous run never
        # leaves stale state. _last_truncated = the degeneration guard fired
        # (per-hop cap or affected≈full) during the most recent run.
        self._last_affected: set[str] = set()
        self._last_truncated: bool = False
        # #6105: run-set diagnostics for factors DROPPED before EP could use
        # them — one dict per skipped factor (operator id, reason, and every
        # input's status). Stashed by run() (reset at entry, appended by
        # `_affected_factors`) so a caller can SEE that a wired operator
        # contributed nothing: a degenerate skip is otherwise a log line
        # while the run still reports `converged=True`, and a whole arm of
        # the graph (a causality map's goal, wired only as a TARGET) is
        # discarded silently.
        self._last_skipped_factors: list[dict] = []
        # #1163 (multi-process EP): the graph-wide EP epoch snapshot for THIS
        # run — captured at load (``_load_cache``), re-read by the flush guard
        # so a stale run (a concurrent ``_mark_dirty`` advanced the epoch
        # mid-run) cannot clobber the newer run's ep_alpha/msg_alpha writes
        # (the #6761 batch-I/O load→flush race). ``_flush_skipped`` records
        # that the guard fired. -1 = no snapshot taken (a DIRECT flush with
        # manually-set caches is unconditional — only load→flush runs are
        # guarded). Reset to -1 at run ENTRY as well (#6211 review): a run
        # that early-returns before ``_load_cache`` took no snapshot, and the
        # dirty-flag sweep keys on this value, so carrying a previous run's
        # epoch here would let a no-op pass clear flags it never recomputed.
        self._run_ep_version: int = -1
        self._flush_skipped: bool = False
        # #16404: read-only truth-store overlay for a record-first decision
        # scenario. ``None`` on every ordinary engine/run.
        self._scenario_overlay = None

    def _hop_query(self, cypher: str, params: dict, *, hop: int | None,
                   phase: str, frontier_size: int | None) -> list:
        """Run one EP pass query, typing an engine timeout (#6211).

        A hop that the engine ABORTS on its own timeout used to escape as a
        bare ``redis.exceptions.ResponseError: Query timed out`` — no hop, no
        frontier size, indistinguishable from a malformed query. Here it becomes
        :class:`EPSubgraphHopError`, which says WHICH hop failed and over how
        large a frontier, while remaining a ``ResponseError`` subclass so every
        existing ``except`` clause (and ``tortoise/retry.py``'s classifier) is
        unaffected.

        Used for every id-set query of a pass, not only the two-hop expansions:
        the seed phase (hop 0), the loop's hops, and the PASS-LEVEL queries that
        walk the finished affected set — factor extraction over thousands of ids
        is the largest query of the whole pass, so leaving it bare would keep
        the issue's exact symptom on one of the paths it measured (#6211 review
        round 2). Those pass-level callers pass ``hop=None``.

        ONLY timeouts are wrapped, deliberately. A ``ResponseError`` that is not
        a timeout (WRONGTYPE, a malformed recipe, a permission refusal) is a
        DIFFERENT failure — it is not "this hop was too big", the remedy is not
        "narrow the pass", and ``retry.py`` classifies some of them (MISCONF,
        write-lock, graph-abort) into retry arms that a rewriting wrapper would
        hide behind a new message. Those re-raise untouched.
        """
        started = time.perf_counter()
        try:
            upper = cypher.upper()
            is_write = any(
                marker in upper
                for marker in ("SET ", "CREATE ", "MERGE ", "DELETE ", "REMOVE ", "DETACH ")
            )
            if is_write:
                return self.g.query(cypher, params=params).result_set
            return _ro_query(self.g)(cypher, params=params).result_set
        except _ResponseError as exc:
            if not _is_query_timeout(exc):
                raise
            raise EPSubgraphHopError(
                hop=hop, phase=phase, frontier_size=frontier_size,
                elapsed_s=time.perf_counter() - started, detail=str(exc),
            ) from exc

    def _graph_ep_version(self) -> int:
        """Current graph-wide EP epoch (the :EpMeta node's ep_version).

        0 on a graph that has never dirtied EP (no EpMeta node yet).
        """
        rows = self._hop_query(
            "MATCH (m:EpMeta) RETURN m.ep_version", {},
            hop=None, phase="ep_epoch", frontier_size=None,
        )
        if not rows:
            return 0
        try:
            return int(rows[0][0])
        except (TypeError, ValueError):
            return 0

    # ── Batch I/O cache (#6761) ──────────────────────────────────

    def _load_cache(self, affected_claims: set[str], *,
                    skip_ep_version: bool = False,
                    prune_labels: bool = False):
        """Load all node params and edge messages into Python dicts."""
        # #1163: the flush guard's load-side snapshot — the epoch as this
        # run SAW the graph. A concurrent _mark_dirty after this point
        # advances the graph epoch; the flush then self-rejects.
        self._run_ep_version = (
            -1 if skip_ep_version else self._graph_ep_version()
        )
        self._flush_skipped = False
        self._node_cache: dict[str, tuple[float, float]] = {}
        self._msg_cache: dict[tuple[str, str, str], tuple[float, float]] = {}
        # Operator-less direct-edge back-messages (#888 W5): the back-message
        # of a direct edge lives ON the edge (r.back_msg_alpha/beta) so each
        # edge has its own slot (fan-out sources don't collide).
        self._back_cache: dict[tuple[str, str, str], tuple[float, float]] = {}
        self._prior_cache: dict[str, tuple[float, float]] = {}
        self._tilt_cache: dict[str, tuple[float, float]] = {}
        self._conflict_cache: dict[str, tuple[float, float, float]] = {}
        self._clamped_boundary: set[str] = set()
        # #16586: O(deg) incoming-edge adjacency indexes + scenario-reusable
        # committed/draft/boundary-cavity caches.
        self._in_msgs_by_claim: dict[str, dict[tuple[str, str, str], None]] = {}
        self._in_backs_by_claim: dict[str, dict[tuple[str, str, str], None]] = {}
        self._clamped_cavity_cache: dict[tuple[str, float], float] = {}
        self._committed_cache: dict[str, tuple[float, float]] = {}
        self._draft_cache: set[str] = set()

        self._immutable_priors: set[str] = set()
        present_labels: list[str] = []
        affected_list = list(affected_claims) if affected_claims else []
        if affected_list:
            # #7853 / #16586: id-anchored read — sweep epistemic labels stopping
            # once every id resolves, and record which labels actually matched
            # in FalkorDB so downstream message/back-message sweeps skip empty
            # labels. Piggyback posterior + status so scenario() needs no second
            # 4-label sweep for _read_committed_beliefs / _filter_draft_ids.
            remaining_ids = list(dict.fromkeys(affected_list))
            for _label in EPISTEMIC_LABELS:
                if prune_labels and not remaining_ids:
                    break
                _probe_ids = remaining_ids if prune_labels else affected_list
                _q = (
                    f"MATCH (n:{_label}) WHERE n.id IN $ids "
                    "RETURN n.id, coalesce(n.ep_alpha,1.0), coalesce(n.ep_beta,1.0), "
                    "       coalesce(n.baseline_set, false), "
                    "       coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
                    "       coalesce(n.posterior_beta, n.ep_beta, 1.0), "
                    "       n.status"
                )
                label_rows = self._hop_query(
                    _q, {"ids": _probe_ids}, hop=None,
                    phase="cache_load", frontier_size=len(_probe_ids),
                )
                if not label_rows:
                    continue
                present_labels.append(_label)
                for cid, a, b, is_baseline, post_a, post_b, status in label_rows:
                    self._node_cache[cid] = (float(a), float(b))
                    self._committed_cache[cid] = (float(post_a), float(post_b))
                    if status == "draft":
                        self._draft_cache.add(cid)
                    # #844: explicit baselines (baseline_set=true) are IMMUTABLE
                    # evidence priors per sdk.py 'NEVER recomputed' contract — EP
                    # must not persist posteriors over them or re-runs drift
                    # (each run re-hydrates the previous posterior as the new
                    # prior → confidence erodes monotonically).
                    if is_baseline:
                        self._immutable_priors.add(cid)
                        self._prior_cache[cid] = (float(a), float(b))
                if prune_labels:
                    remaining_ids = [
                        cid for cid in remaining_ids if cid not in self._node_cache
                    ]
            overlay = getattr(self, "_scenario_overlay", None)
            if isinstance(overlay, dict):
                ov_nodes = overlay.get("nodes") or {}
                ov_labels = overlay.get("labels") or {}
                from .weights import point_prior_from_record_props

                for cid in affected_list:
                    props = ov_nodes.get(cid)
                    if isinstance(props, dict) and props.get("status") == "draft":
                        self._draft_cache.add(cid)
                    if cid in self._node_cache:
                        continue
                    if not isinstance(props, dict):
                        continue
                    if ((ov_labels.get(cid) or "Point")
                            not in EPISTEMIC_LABELS):
                        continue
                    _a, _b, _immutable = point_prior_from_record_props(props)
                    self._node_cache[cid] = (float(_a), float(_b))
                    self._committed_cache[cid] = (float(_a), float(_b))
                    if _immutable:
                        self._immutable_priors.add(cid)
                        self._prior_cache[cid] = (float(_a), float(_b))

        _edge_labels = (
            tuple(present_labels) if prune_labels else EPISTEMIC_LABELS
        )
        if affected_list and _edge_labels:
            # #7853 / #16586: c is the id-anchored side (c.id IN $ids) — sweep
            # only labels present in FalkorDB (when prune_labels=True) and read
            # IMPL|NAND in one query per label instead of 2 × 4 = 8 queries.
            for _label in _edge_labels:
                _q = (
                    f"MATCH (c:{_label}) WHERE c.id IN $ids "
                    "WITH * "
                    "MATCH (o:Point)-[r:IMPL|NAND]->(c) "
                    "RETURN o.id, c.id, type(r), "
                    "       coalesce(r.msg_alpha,0.0), coalesce(r.msg_beta,0.0), "
                    "       (o.is_operator = true OR o.op_type IS NOT NULL), "
                    "       o.label, r.label"
                )
                for (oid, cid, rel, ma, mb, _op_shape,
                     _op_label, _edge_label) in self._hop_query(
                    _q, {"ids": affected_list}, hop=None,
                    phase="cache_load", frontier_size=len(affected_list),
                ):
                    # Operator predicate lives on an operator Point's label;
                    # direct-edge predicate on r.label. Plain nodes' `label`
                    # is a display property and must not filter their edges.
                    if (
                        (_op_shape and _is_definitional_measurement_predicate(_op_label))
                        or _is_definitional_measurement_predicate(_edge_label)
                    ):
                        continue
                    self._msg_cache[(oid, cid, rel)] = (float(ma), float(mb))

        if affected_list:
            # #7853/#7902: back-messages live on DIRECT edges
            # (a)-[:IMPL|NAND]->(b). Both endpoints are id-anchored by the
            # write path (#7902 widened create_direct_edge to the four
            # epistemic labels), so sweep each endpoint's label in turn and
            # widen the other traversal position with the disjunction
            # (live.epistemic_disjunction) — a :Subject/:Object/:Event endpoint
            # direct edge must load its back-message slot.
            #
            # #6211: `(a.id IN $ids OR b.id IN $ids)` forces a whole-edge-scan
            # plan (measured 0.30 s on a 23k-node / 160k-edge graph, flat with
            # the affected-set size), so the sweep is split into the two
            # endpoint-anchored halves — the union is the OR's row set, and a
            # row both halves see is the same edge, so the (src, tgt, rel) key
            # is written identically either way.
            if _edge_labels:
                back_rows: list = []
                for _anchor in ("b", "a"):
                    _conds = [
                        "coalesce(r.direction, 'bidirectional') IN "
                        "['bidirectional', '<->', '<-']",
                    ]
                    if _anchor == "b":
                        # b carries the sweep label, so only the SOURCE needs the
                        # disjunction (the pre-#6211 shape).
                        _conds.insert(0, epistemic_disjunction("a"))
                    else:
                        # a is anchored by its own label; b is the widened end.
                        _conds.insert(0, epistemic_disjunction("b"))
                    _cond_str = " AND ".join(_conds)
                    for _label in _edge_labels:
                        _q = (
                            f"MATCH ({_anchor}:{_label}) WHERE {_anchor}.id IN $ids "
                            + _EP_ANCHOR_BARRIER +
                            "MATCH (a)-[r:IMPL|NAND]->(b) "
                            f"WHERE {_cond_str} "
                            "RETURN a.id, b.id, type(r), "
                            "       coalesce(r.back_msg_alpha,0.0), "
                            "       coalesce(r.back_msg_beta,0.0), "
                            "       (a.is_operator = true OR a.op_type IS NOT NULL), "
                            "       a.label, r.label"
                        )
                        back_rows.extend(self._hop_query(
                            _q, {"ids": affected_list}, hop=None,
                            phase="cache_load",
                            frontier_size=len(affected_list),
                        ))
                for (src, tgt, rel, ma, mb, _src_shape,
                     _src_label, _pred) in back_rows:
                    if (
                        (_src_shape and _is_definitional_measurement_predicate(_src_label))
                        or _is_definitional_measurement_predicate(_pred)
                    ):
                        continue
                    self._back_cache[(src, tgt, rel)] = (float(ma), float(mb))
            overlay = getattr(self, "_scenario_overlay", None)
            if isinstance(overlay, dict):
                ov_ops = overlay.get("operators") or {}
                for _op_id, _entry in ov_ops.items():
                    if not isinstance(_entry, dict):
                        continue
                    _op_props = _entry.get("props") or {}
                    if _is_definitional_measurement_predicate(
                            _op_props.get("label")):
                        continue
                    _op_type = (_op_props.get("op_type") or "IMPL")
                    _rel = mechanism_rel_type(_op_type)
                    for _e in _entry.get("edges") or []:
                        _tgt = _e.get("tgt")
                        if isinstance(_tgt, str) and _tgt:
                            self._msg_cache.setdefault(
                                (_op_id, _tgt, _rel), (0.0, 0.0))
                for _edge in overlay.get("direct_edges") or []:
                    if not isinstance(_edge, dict):
                        continue
                    _src = _edge.get("src")
                    _tgt = _edge.get("tgt")
                    _rel = _edge.get("rel")
                    if _is_definitional_measurement_predicate(
                            _edge.get("label")):
                        continue
                    if (isinstance(_src, str) and isinstance(_tgt, str)
                            and _rel in ("IMPL", "NAND")):
                        self._msg_cache.setdefault(
                            (_src, _tgt, _rel), (0.0, 0.0))
                        self._back_cache.setdefault(
                            (_src, _tgt, _rel), (0.0, 0.0))
        # Seed running tilt totals and per-claim incoming-edge indexes so
        # iteration-0 cavities and posterior rebuilds are O(deg), never O(|E|).
        for _cid in affected_list:
            self._tilt_cache[_cid] = (0.0, 0.0)
        for _key, (_ma, _mb) in self._msg_cache.items():
            _cid = _key[1]
            self._in_msgs_by_claim.setdefault(_cid, {})[_key] = None
            _lam = float(_ma) - float(_mb)
            if _lam != 0.0:
                _p, _n = self._tilt_cache.get(_cid, (0.0, 0.0))
                if _lam >= 0.0:
                    self._tilt_cache[_cid] = (_p + _lam, _n)
                else:
                    self._tilt_cache[_cid] = (_p, _n - _lam)
        for _key, (_ma, _mb) in self._back_cache.items():
            _src = _key[0]
            self._in_backs_by_claim.setdefault(_src, {})[_key] = None
            _lam = float(_ma) - float(_mb)
            if _lam != 0.0:
                _p, _n = self._tilt_cache.get(_src, (0.0, 0.0))
                if _lam >= 0.0:
                    self._tilt_cache[_src] = (_p + _lam, _n)
                else:
                    self._tilt_cache[_src] = (_p, _n - _lam)

    def _flush_cache(self) -> bool:
        """Write all cached data back to FalkorDB in batch.

        Attribute-safe (#330): caches may be absent (never loaded, or removed
        by the per-run lifecycle) — flush whatever is present.

        #1163 (multi-process EP): stale-run guard — when the graph's
        ep_version advanced past the version this run loaded (``_run_ep_version``
        — a concurrent process marked something dirty mid-run, so this run's
        cached state is stale), the ENTIRE flush is rejected: no ep_alpha/
        msg_alpha writes interleave with the newer run's. ``self._flush_skipped``
        records the rejection for the dreamer (confidence write-back + dirty-
        flag sweep must also stand down). Returns True when the flush ran (or
        had nothing to write), False when the stale-run guard rejected it.
        """
        if (getattr(self, "_node_cache", None)
                or getattr(self, "_msg_cache", None)
                or getattr(self, "_back_cache", None)):
            current = self._graph_ep_version()
            if self._run_ep_version >= 0 and current > self._run_ep_version:
                # A concurrent write marked claims dirty mid-run: reject this
                # stale flush rather than clobber the newer run's writes.
                # Only load→flush runs are guarded (a snapshot exists); a
                # direct flush with manually-set caches is unconditional.
                self._flush_skipped = True
                return False
        self._flush_skipped = False
        if getattr(self, "_node_cache", None):
            immutable = getattr(self, "_immutable_priors", set())
            conflicts = getattr(self, "_conflict_cache", {})
            params_list = [
                {"id": cid, "a": a, "b": b,
                 "c": round(a/(a+b), 4) if (a + b) > 0 else 0.5,
                 "keep_prior": cid in immutable,
                 "conflict": round(conflicts[cid][0], 6) if cid in conflicts else 0.0,
                 "pos_tilt": round(conflicts[cid][1], 6) if cid in conflicts else 0.0,
                 "neg_tilt": round(conflicts[cid][2], 6) if cid in conflicts else 0.0}
                for cid, (a, b) in self._node_cache.items()
            ]
            result = None
            written: set = set()
            # #7853: id-anchored batch write — sweep the epistemic labels so
            # each node is written through its own label's id index (the
            # Point arm stays the hot, indexed first probe).
            for _q in epistemic_label_queries(
                "UNWIND $params AS p "
                "MATCH (n:{label} {id: p.id}) "
                # n.posterior_alpha/beta = the true EP posterior (preferred by
                # _read_node/compute_confidence — resolves observability for
                # baseline'd claims, #852 review P1). n.confidence = posterior
                # mean. n.ep_alpha/beta stay as IMMUTABLE priors for baseline'd
                # claims (re-run stability), posteriors for others (back-compat).
                "SET n.confidence = p.c, "
                "    n.posterior_alpha = p.a, n.posterior_beta = p.b, "
                "    n.ep_conflict = p.conflict, "
                "    n.ep_support_pressure = p.pos_tilt, "
                "    n.ep_attack_pressure = p.neg_tilt, "
                "    n.ep_alpha = CASE WHEN p.keep_prior THEN n.ep_alpha ELSE p.a END, "
                "    n.ep_beta  = CASE WHEN p.keep_prior THEN n.ep_beta  ELSE p.b END "
                "RETURN n.id"
            ):
                result = self._hop_query(
                    _q, {"params": params_list}, hop=None,
                    phase="cache_flush", frontier_size=len(params_list),
                )
                written.update(row[0] for row in result)
            # #2884 D3: journal EXACTLY what this statement committed — one
            # ConfidenceChanged per MATCHed node, once per flush (the cache
            # is the batched accumulator; emitting per EP iteration would
            # blow up the journal). ``RETURN n.id`` makes the journal set the
            # committed set: a cache entry whose Point vanished mid-run is
            # NOT journaled as a write. The stale-run guard above already
            # returned before any write, so a rejected flush journals nothing.
            if self._emit is not None:
                for p in params_list:
                    if p["id"] in written:
                        self._emit(
                            "ConfidenceChanged", id=p["id"],
                            confidence=p["c"], posterior_alpha=p["a"],
                            posterior_beta=p["b"],
                            ep_conflict=p["conflict"],
                            ep_support_pressure=p["pos_tilt"],
                            ep_attack_pressure=p["neg_tilt"],
                        )

        if getattr(self, "_msg_cache", None):
            for rel in ("IMPL", "NAND"):
                params_list = [
                    {"oid": oid, "cid": cid, "a": ma, "b": mb}
                    for (oid, cid, r), (ma, mb) in self._msg_cache.items()
                    if r == rel
                ]
                if params_list:
                    # #7853: o is id-anchored (the operator); drop the child's
                    # label and filter the traversal with the disjunction —
                    # no index is lost (the edge is reached FROM o).
                    result = self._hop_query(
                        f"UNWIND $params AS p "
                        f"MATCH (o:Point {{id: p.oid}})-[r:{rel}]->(c) "
                        f"WHERE {epistemic_disjunction('c')} "
                        "AND c.id = p.cid "
                        "SET r.msg_alpha = p.a, r.msg_beta = p.b "
                        "RETURN p.oid, p.cid, p.a, p.b",
                        {"params": params_list}, hop=None,
                        phase="cache_flush", frontier_size=len(params_list),
                    )
                    # #5380: journal EXACTLY the edges this statement
                    # committed. ``RETURN`` makes the journal set the committed
                    # set — a parameter whose edge vanished mid-run is NOT
                    # journaled as a write (the node arm's `RETURN n.id`
                    # discipline, above).
                    for _oid, _cid, _a, _b in result:
                        self._emit_edge_message(
                            _oid, _cid, rel, self.EDGE_MESSAGE_FWD_SLOTS,
                            (_a, _b))

        if getattr(self, "_back_cache", None):
            for rel in ("IMPL", "NAND"):
                params_list = [
                    {"src": src, "tgt": tgt, "a": ma, "b": mb}
                    for (src, tgt, r), (ma, mb) in self._back_cache.items()
                    if r == rel
                ]
                if params_list:
                    # #7902: both endpoints of a direct edge may carry any
                    # epistemic label. Sweep the SOURCE label (id index kept)
                    # and widen the TARGET traversal position — a non-Point
                    # direct-edge back-message must persist.
                    for _q in epistemic_label_queries(
                        f"UNWIND $params AS p "
                        f"MATCH (o:{{label}} {{id:p.src}})-[r:{rel}]->(c) "
                        f"WHERE {epistemic_disjunction('c')} "
                        "AND c.id = p.tgt "
                        "SET r.back_msg_alpha = p.a, r.back_msg_beta = p.b "
                        "RETURN p.src, p.tgt, p.a, p.b"
                    ):
                        _res = self._hop_query(
                            _q, {"params": params_list}, hop=None,
                            phase="cache_flush", frontier_size=len(params_list),
                        )
                        # #5380: one record per committed edge, per label.
                        for _s, _t, _a, _b in _res:
                            self._emit_edge_message(
                                _s, _t, rel,
                                self.EDGE_MESSAGE_BACK_SLOTS, (_a, _b))
        return True

    def _clear_caches(self) -> None:
        """Remove the batch caches so post-run reads hit the graph (#330)."""
        for _attr in ("_node_cache", "_msg_cache", "_back_cache",
                      "_prior_cache", "_tilt_cache", "_conflict_cache",
                      "_clamped_boundary", "_active_evidence",
                      "_in_msgs_by_claim", "_in_backs_by_claim",
                      "_clamped_cavity_cache", "_committed_cache",
                      "_draft_cache", "_participant_labels"):
            if hasattr(self, _attr):
                delattr(self, _attr)

    # ── #5380: edge-message durability journaling ────────────────
    # The four edge-resident EP message slots, paired by direction. The emit
    # sites below pass the two PAIR constants — never a literal — and
    # `tests/test_4503_edge_relationship_accounting.py` pins the flat
    # `EDGE_MESSAGE_SLOTS` equal to the projection fold's
    # `projection.entities.EDGE_MESSAGE_PROPS` and to
    # `tools.edge_census.EP_EDGE_SLOTS`, so a fifth slot added to one copy of
    # the vocabulary reds that pin instead of drifting silently.
    EDGE_MESSAGE_FWD_SLOTS: tuple = ("msg_alpha", "msg_beta")
    EDGE_MESSAGE_BACK_SLOTS: tuple = ("back_msg_alpha", "back_msg_beta")
    EDGE_MESSAGE_SLOTS: tuple = (EDGE_MESSAGE_FWD_SLOTS
                                 + EDGE_MESSAGE_BACK_SLOTS)

    def _emit_edge_message(self, src: str, tgt: str, rel: str,
                           keys: tuple, values: tuple) -> None:
        """Journal ONE committed edge-message write (#5380).

        ``_emit`` is ``None`` on a journal-less lane, so the graph-only path
        stays byte-identical to the pre-#5380 behaviour (no emission, no
        extra read). The record carries the edge IDENTITY
        (``src``/``tgt``/``rel`` — the edge has no node id of its own, the
        same flat composite ``DirectEdgeCreated`` uses) plus the slot values
        actually committed, mirroring the node arm's ``RETURN n.id``
        discipline above: the journal set IS the committed set.

        Called ONCE per committed edge, never per EP iteration — the caches
        are the batched accumulator (#6761's load→flush boundary).
        """
        if self._emit is None:
            return
        self._emit("EdgeMessageChanged", op="set",
                   id=f"{src}->{tgt}:{rel}", src=src, tgt=tgt, rel=rel,
                   **dict(zip(keys, values, strict=True)))

    def _emit_edge_message_clear(self, scope: str,
                                 point_ids: list | None = None) -> None:
        """Journal ONE committed edge-message INVALIDATION (#5380).

        A BULK record, deliberately not one-per-edge: the live clear is a
        single Cypher ``REMOVE`` over a whole scope, and enumerating its edges
        to journal per-edge records would turn a documented-cheap full drop
        into an O(#edges) result-set materialization on a hot write path
        (``create_point`` with a baseline reaches the full-graph drop).
        ``scope`` names the live query the replay fold re-runs; a record is
        emitted whenever the live statement MATCHED at least one edge. Its
        ``RETURN count`` is the matched-edge count, NOT the number of edges
        that actually carried message state — a topology change that merely
        touches a bare edge still emits a record.

        Without this leg the fold would RESURRECT seeds the live graph had
        dropped — the #330 live/replay parity break, arriving the moment the
        write leg above starts journaling: pre-#5380 a rebuild produced bare
        edges, which happened to agree with a post-clear live graph.
        """
        if self._emit is None:
            return
        payload: dict = {"op": "clear", "scope": scope}
        if point_ids is not None:
            payload["point_ids"] = [p for p in point_ids if isinstance(p, str)]
        self._emit("EdgeMessageChanged", id="edge-messages-clear", **payload)

    # ── Cached read/write ────────────────────────────────────────

    def _read_node(self, node_id: str) -> tuple[float, float]:
        # #330: capture once — a concurrent run() may delattr the cache between
        # the hasattr check and the read (TOCTOU); a local None falls through
        # to the graph instead of raising AttributeError.
        _cache = getattr(self, '_node_cache', None)
        if _cache is not None and node_id in _cache:
            return _cache[node_id]
        # #7853: id-anchored — sweep the epistemic labels, Point first
        # (indexed hot path).
        for _q in epistemic_label_queries(
            "MATCH (n:{label} {id:$id}) "
            "RETURN coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
            "       coalesce(n.posterior_beta, n.ep_beta, 1.0)"
        ):
            rows = _ro_query(self.g)(_q, params={"id": node_id}).result_set
            if rows:
                return (float(rows[0][0]), float(rows[0][1]))
        return (1.0, 1.0)

    def _write_node(self, node_id: str, alpha: float, beta: float) -> None:
        _cache = getattr(self, '_node_cache', None)
        if _cache is not None:
            _cache[node_id] = (alpha, beta)
            return
        # #330: guard degenerate (0,0) params — uniform fallback instead of ZDE
        mean = round(alpha / (alpha + beta), 4) if (alpha + beta) > 0 else 0.5
        # #852 round-6: mirror _flush_cache — baseline'd claims keep their
        # immutable prior; posterior written separately for observability.
        # #7853: id-anchored — sweep the epistemic labels (Point first).
        matched = False
        extra_set = ""
        params: dict[str, object] = {
            "id": node_id, "a": alpha, "b": beta, "c": mean,
        }
        emit_extra: dict[str, float] = {}
        _cc = getattr(self, "_conflict_cache", None)
        _ctuple = _cc.get(node_id) if _cc is not None else getattr(
            self, "_direct_conflict", {}).get(node_id)
        if _ctuple is not None:
            c_r = round(float(_ctuple[0]), 6)
            p_r = round(float(_ctuple[1]), 6)
            n_r = round(float(_ctuple[2]), 6)
            extra_set = (
                ", n.ep_conflict=$conflict, "
                "n.ep_support_pressure=$pos_tilt, "
                "n.ep_attack_pressure=$neg_tilt "
            )
            params["conflict"] = c_r
            params["pos_tilt"] = p_r
            params["neg_tilt"] = n_r
            emit_extra = {
                "ep_conflict": c_r,
                "ep_support_pressure": p_r,
                "ep_attack_pressure": n_r,
            }
        for _q in epistemic_label_queries(
            "MATCH (n:{label} {id:$id}) "
            "SET n.confidence=$c, n.posterior_alpha=$a, n.posterior_beta=$b"
            + extra_set +
            ",    n.ep_alpha=CASE WHEN coalesce(n.baseline_set,false) "
            "                    THEN n.ep_alpha ELSE $a END, "
            "    n.ep_beta =CASE WHEN coalesce(n.baseline_set,false) "
            "                    THEN n.ep_beta  ELSE $b END "
            "RETURN n.id"
        ):
            result = self.g.query(_q, params=params)
            if result.result_set:
                matched = True
        # #2884 D3: the DIRECT (no-cache) path is a committed write — journal
        # it here; the cached path defers to _flush_cache's batched emit.
        # Guard on the MATCH: a missing Point committed nothing.
        if self._emit is not None and matched:
            self._emit("ConfidenceChanged", id=node_id, confidence=mean,
                       posterior_alpha=alpha, posterior_beta=beta,
                       **emit_extra)

    def _read_message(self, op_id: str, claim_id: str,
                      rel_type: str = "IMPL") -> tuple[float, float]:
        _validate_ep_rel(rel_type)
        key = (op_id, claim_id, rel_type)
        _cache = getattr(self, '_msg_cache', None)
        if _cache is not None and key in _cache:
            return _cache[key]
        rows = _ro_query(self.g)(
            f"MATCH (o:Point {{id:$oid}})-[r:{rel_type}]->(c) "
            f"WHERE {epistemic_disjunction('c')} AND c.id = $cid "
            "RETURN coalesce(r.msg_alpha, 0.0), coalesce(r.msg_beta, 0.0)",
            params={"oid": op_id, "cid": claim_id},
        ).result_set
        return (float(rows[0][0]), float(rows[0][1])) if rows else (0.0, 0.0)

    #: A message is a DELIVERY only if it is larger than the floating-point noise
    #: of the arithmetic that produced it — a RELATIVE bound on the addressed
    #: node's own natural-parameter magnitude.
    #:
    #: ⛔ RELATIVE, because the null message is not a constant. With a flat
    #: potential (`weight: 0.0`) `_update_factor`'s `raw_eta = new_eta - cav_eta`
    #: subtracts the node's own natural parameters from themselves, so what
    #: remains is CANCELLATION. MEASURED on a `weight: 0.0` direct edge at
    #: `n_quad=12`, `damping=0.5`, target `(15, 1)`: `6.0e-14` at `(9, 1)`,
    #: `1.7e-12` at `(19, 1)`, `1.1e-12` at `(41, 5.1)`, `2.5e-10` at `(101, 1)`
    #: — non-monotone in the belief, so no constant can bound it. That is why an
    #: absolute floor failed: on the first version of this guard (`1e-12`
    #: absolute) `(9, 1)` was correct while `(19, 1)` republished a committed
    #: `0.95` as a fabricated `0.5`.
    #:
    #: `1e-9` is set from measured margins on BOTH sides. Every figure below is a
    #: reading of that one configuration, not a model of it: the block deliberately
    #: states no functional form, because the quantity is noise-dominated.
    #:
    #: NULL side (residue as a fraction of the floor; it must stay below 1):
    #: `7.4e-6` at `(9, 1)`, `9.3e-5` at `(19, 1)`, `2.0e-5` at `(28, 3.5)`,
    #: `2.7e-5` at `(41, 5.1)`, `2.5e-3` at `(101, 1)`, `1.7e-3` at `(201, 1)`,
    #: `1.7e-2` at `(401, 1)`, `1.1e-1` at `(900, 1)`, `9.1e-2` at `(1024, 1)`.
    #: This side is what bounds the constant from BELOW: the tightest measured
    #: margin anywhere the guard can run is ~8.8x (at `(900, 1)`, ~11x at
    #: `(1024, 1)`), and larger beliefs are not a regime it is consulted in —
    #: MEASURED, the moment is finite at `(1024, 1)` and not finite at
    #: `(1025, 1)`, so above that the engine returns no number to classify.
    #: Tightening the constant shrinks that already-narrow band rather than
    #: buying real-message margin for free.
    #:
    #: REAL side: the smallest information-bearing message measured is ~3.1e4x
    #: the floor (a 999-input star at `damping=0.5`; ~2.6e4x for a 50-input star
    #: at `damping=0.02`). The tightest approach found is ~1.7x, for a
    #: deliberately extreme 4999-input star at `damping=0.02` — recorded because it
    #: is the closest approach found, not because it is reachable in practice.
    #:
    #: ⛔ What is NOT claimed: that a message under this floor is below the
    #: arithmetic's RESOLUTION. It is not. The residue is `7.4e-15` of the node's
    #: magnitude at `(9, 1)` and `9.1e-11` at `(1024, 1)`, so a message under the
    #: (much larger) floor is resolved fine and moves the node by exactly that
    #: much. It is filtered because a move that small is not a CHANGE under the
    #: engine's own convergence notion: `_update_factor`'s damping and this arm's
    #: convergence test (a RELATIVE change against `tol`, engine default `1e-4`)
    #: both treat it as no move. ⛔ Do not tighten this toward the residue level;
    #: that re-opens the fabricated uniform at `(19, 1)`.
    SCENARIO_MESSAGE_RTOL = 1e-9

    def _message_informs(self, claim_id: str,
                         msg_alpha: float, msg_beta: float,
                         scale: float | None = None) -> bool:
        """True iff a message carries information, i.e. is not the null message.

        ONE authority for BOTH write paths (`_write_message` and
        `_write_back_message`). Two guards written separately is how the forward
        path came to be guarded while the back path was not (#15151) — one node's
        answer then depended on which storage edge its factor happened to use.

        A `(0, 0)` write is a CLEAR, not a delivery: `_update_nary_factor` writes
        one to the endpoint a `->` / `<-` direction does NOT reach so that the
        direction holds. A write that is null by this class's criterion is treated
        the same way — as a clear. ⛔ That criterion is NOT "below the arithmetic's
        resolution": the residue spans `7.4e-15` … `9.1e-11` of the node's
        magnitude across the measured range, all far below the `1e-9` floor, so a
        message under the floor IS resolved and does move the node by exactly that
        much. It is filtered because a move that small is not a change under the
        engine's own convergence notion (see `SCENARIO_MESSAGE_RTOL`) — read that
        constant for the measurements and do NOT tighten this floor toward the
        residue level; that re-opens the fabricated-uniform defect at `(19, 1)`.
        """
        if scale is None:
            # Fallback for a caller with no operand in hand: the node's
            # magnitude AS IT STANDS NOW. ⛔ Not the default, and not sound on
            # its own — a node's magnitude changes between the pass that
            # computed a message and the pass that classifies one, and after a
            # collapse it can be many orders smaller than the arithmetic that
            # produced the residue (#15151 round 6). Every pass-time caller
            # passes `scale` computed from the operands it actually used.
            _cache = getattr(self, '_node_cache', None)
            a, b = _cache.get(claim_id, (1.0, 1.0)) if _cache else (1.0, 1.0)
            scale = max(abs(float(a) - 1.0), abs(float(b) - 1.0), 1.0)
        # The natural-parameter magnitude of the SUBTRACTION that produced this
        # message, passed by the caller that performed it; 1.0 is a floor so a
        # near-uniform node still has a bound rather than a zero one.
        floor = self.SCENARIO_MESSAGE_RTOL * max(float(scale), 1.0)
        return (abs(float(msg_alpha)) > floor
                or abs(float(msg_beta)) > floor)

    def _write_message(self, op_id: str, claim_id: str,
                       msg_alpha: float, msg_beta: float,
                       rel_type: str = "IMPL",
                       raw: tuple[float, float] | None = None,
                       scale: float | None = None) -> None:
        key = (op_id, claim_id, rel_type)
        # #15151: the scenario arm records which claims a factor actually MOVED.
        # The cache KEY is not that record — `_load_cache` manufactures a
        # `(0.0, 0.0)` slot for every incoming edge even when the edge carries no
        # message at all, so key-membership counts a node nothing reached. A
        # WRITE is the event, and this is the only place a forward message is
        # written. `run()` never sets the attribute, so it is untouched.
        _clamped = getattr(self, "_clamped_boundary", None)
        if _clamped and claim_id in _clamped:
            # Boundary nodes in scenario() are clamped to their committed
            # marginal; keep their incoming messages and _tilt_cache frozen so
            # cut-edge cavities stay anchored to the committed state.
            return
        _touched = getattr(self, '_scenario_touched', None)
        _cache = getattr(self, '_msg_cache', None)
        _prev_msg = _cache.get(key, (0.0, 0.0)) if _cache is not None else (0.0, 0.0)
        _raw_pair = raw if raw is not None else (msg_alpha, msg_beta)
        if _touched is not None:
            _prev_lam = float(_prev_msg[0]) - float(_prev_msg[1])
            _raw_lam = float(_raw_pair[0]) - float(_raw_pair[1])
            _clears_nonzero = (
                abs(_prev_lam) > 1e-12
                and abs(_raw_lam - _prev_lam) > 1e-9 * max(
                    float(scale or 1.0), abs(_prev_lam), 1.0)
            )
            if self._message_informs(claim_id, *_raw_pair, scale=scale) or _clears_nonzero:
                _touched.add(claim_id)
        _validate_ep_rel(rel_type)
        if _cache is not None:
            _is_new = key not in _cache
            _cache[key] = (msg_alpha, msg_beta)
            if _is_new:
                _im = getattr(self, "_in_msgs_by_claim", None)
                if _im is not None:
                    _im.setdefault(claim_id, {})[key] = None
            _tc = getattr(self, "_tilt_cache", None)
            if _tc is not None:
                _p_tot, _n_tot = _tc.get(claim_id, (0.0, 0.0))
                _old_l = float(_prev_msg[0]) - float(_prev_msg[1])
                _new_l = float(msg_alpha) - float(msg_beta)
                if _old_l >= 0.0:
                    _p_tot -= _old_l
                else:
                    _n_tot -= -_old_l
                if _new_l >= 0.0:
                    _p_tot += _new_l
                else:
                    _n_tot += -_new_l
                _tc[claim_id] = (max(_p_tot, 0.0), max(_n_tot, 0.0))
            return
        result = self.g.query(
            f"MATCH (o:Point {{id:$oid}})-[r:{rel_type}]->(c) "
            f"WHERE {epistemic_disjunction('c')} AND c.id = $cid "
            "SET r.msg_alpha=$a, r.msg_beta=$b RETURN c.id",
            params={"oid": op_id, "cid": claim_id, "a": msg_alpha, "b": msg_beta},
        )
        # #5380: the DIRECT (no-cache) path is a committed write — journal it
        # here; the cached path defers to ``_flush_cache``'s batched emit.
        # Guard on the MATCH, exactly as ``_write_node`` does: a missing edge
        # committed nothing.
        if result.result_set:
            self._emit_edge_message(op_id, claim_id, rel_type,
                                    self.EDGE_MESSAGE_FWD_SLOTS,
                                    (msg_alpha, msg_beta))

    # ── Operator-less direct-edge back-messages (#888 W5) ──────────
    # The back-message of a direct edge (src)-[r]->(tgt) lives ON the edge
    # as r.back_msg_alpha/r.back_msg_beta (distinct from the forward
    # message r.msg_alpha/r.msg_beta), so every direct edge has its own
    # back-message slot and fan-out sources do not collide.

    def _read_back_message(self, src_id: str, tgt_id: str,
                           rel_type: str = "IMPL") -> tuple[float, float]:
        _validate_ep_rel(rel_type)
        key = (src_id, tgt_id, rel_type)
        _cache = getattr(self, '_back_cache', None)
        if _cache is not None and key in _cache:
            return _cache[key]
        rows = []
        # #7902: the SOURCE endpoint of a direct edge may be any epistemic
        # label — sweep it (id index) and widen the target by traversal.
        for _q in epistemic_label_queries(
            f"MATCH (o:{{label}} {{id:$oid}})-[r:{rel_type}]->(c) "
            f"WHERE {epistemic_disjunction('c')} AND c.id = $cid "
            "RETURN coalesce(r.back_msg_alpha, 0.0), coalesce(r.back_msg_beta, 0.0)"
        ):
            rows = _ro_query(self.g)(
                _q, params={"oid": src_id, "cid": tgt_id}).result_set
            if rows:
                break
        return (float(rows[0][0]), float(rows[0][1])) if rows else (0.0, 0.0)

    def _write_back_message(self, src_id: str, tgt_id: str,
                            msg_alpha: float, msg_beta: float,
                            rel_type: str = "IMPL",
                            raw: tuple[float, float] | None = None,
                            scale: float | None = None) -> None:
        _validate_ep_rel(rel_type)
        key = (src_id, tgt_id, rel_type)
        # #15151: a back-message is written ON the direct edge but bears on the
        # SOURCE claim's posterior (see `_update_claim_posterior`), so the source
        # is what the scenario arm's touch record must name — and, as on the
        # forward path, a null message is NOT a delivery. The SAME predicate,
        # deliberately: a separately-written guard is what let the forward path be
        # guarded while this one was not.
        _clamped = getattr(self, "_clamped_boundary", None)
        if _clamped and src_id in _clamped:
            return
        _touched = getattr(self, '_scenario_touched', None)
        _cache = getattr(self, '_back_cache', None)
        _prev_msg = _cache.get(key, (0.0, 0.0)) if _cache is not None else (0.0, 0.0)
        _raw_pair = raw if raw is not None else (msg_alpha, msg_beta)
        if _touched is not None:
            _prev_lam = float(_prev_msg[0]) - float(_prev_msg[1])
            _raw_lam = float(_raw_pair[0]) - float(_raw_pair[1])
            _clears_nonzero = (
                abs(_prev_lam) > 1e-12
                and abs(_raw_lam - _prev_lam) > 1e-9 * max(
                    float(scale or 1.0), abs(_prev_lam), 1.0)
            )
            if self._message_informs(src_id, *_raw_pair, scale=scale) or _clears_nonzero:
                _touched.add(src_id)
        if _cache is not None:
            _is_new = key not in _cache
            _cache[key] = (msg_alpha, msg_beta)
            if _is_new:
                _ib = getattr(self, "_in_backs_by_claim", None)
                if _ib is not None:
                    _ib.setdefault(src_id, {})[key] = None
            _tc = getattr(self, "_tilt_cache", None)
            if _tc is not None:
                _p_tot, _n_tot = _tc.get(src_id, (0.0, 0.0))
                _old_l = float(_prev_msg[0]) - float(_prev_msg[1])
                _new_l = float(msg_alpha) - float(msg_beta)
                if _old_l >= 0.0:
                    _p_tot -= _old_l
                else:
                    _n_tot -= -_old_l
                if _new_l >= 0.0:
                    _p_tot += _new_l
                else:
                    _n_tot += -_new_l
                _tc[src_id] = (max(_p_tot, 0.0), max(_n_tot, 0.0))
            return
        # #7902: sweep the SOURCE label (id index); widen the target traversal.
        for _q in epistemic_label_queries(
            f"MATCH (o:{{label}} {{id:$oid}})-[r:{rel_type}]->(c) "
            f"WHERE {epistemic_disjunction('c')} AND c.id = $cid "
            "SET r.back_msg_alpha=$a, r.back_msg_beta=$b RETURN c.id"
        ):
            _res = self.g.query(_q, params={
                "oid": src_id, "cid": tgt_id, "a": msg_alpha, "b": msg_beta})
            # #5380: journal the committed write (direct, no-cache path).
            if _res.result_set:
                self._emit_edge_message(
                    src_id, tgt_id, rel_type,
                    self.EDGE_MESSAGE_BACK_SLOTS,
                    (msg_alpha, msg_beta))

    # ── Natural parameter helpers ─────────────────────────────────

    @staticmethod
    def _natural_from_beta(alpha: float, beta: float) -> tuple[float, float]:
        return (alpha - 1, beta - 1)

    @staticmethod
    def _beta_from_natural(eta1: float, eta2: float) -> tuple[float, float]:
        return (max(eta1 + 1, 0.01), max(eta2 + 1, 0.01))

    def _posterior_natural(self, claim_id: str) -> tuple[float, float]:
        alpha, beta = self._read_node(claim_id)
        return self._natural_from_beta(alpha, beta)


    def _cavity_natural(self, claim_id: str, op_id: str,
                        rel_type: str) -> tuple[float, float]:
        post_eta1, post_eta2 = self._posterior_natural(claim_id)
        msg_eta1, msg_eta2 = self._read_message(op_id, claim_id, rel_type)
        return (post_eta1 - msg_eta1, post_eta2 - msg_eta2)

    # ── Single-factor EP update ───────────────────────────────────

    def _is_strong(self, claim_id: str, threshold: float = 0.85) -> bool:
        """True if the claim's current belief is at/above the given threshold.

        Utility predicate (reads posterior-first, consistent with
        _read_node). The #86 bidirectional-IMPL back-message hack that was
        its production caller was removed in #855 (difference coupling
        handles upward damage naturally) — retained for defensive utility
        and the zero-division guard test.
        """
        _cache = getattr(self, "_node_cache", None)
        if _cache is not None and claim_id in _cache:
            a, b = _cache[claim_id]
            mean = a / (a + b) if (a + b) > 0 else 0.5
            return mean >= threshold
        rows = []
        # #7853: id-anchored — sweep the epistemic labels (Point first).
        for _q in epistemic_label_queries(
            "MATCH (n:{label} {id:$id}) "
            "RETURN coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
            "       coalesce(n.posterior_beta, n.ep_beta, 1.0)"
        ):
            rows = _ro_query(self.g)(_q, params={"id": claim_id}).result_set
            if rows:
                break
        if not rows or rows[0][0] is None:
            return False
        a, b = float(rows[0][0]), float(rows[0][1])
        # #330: guard degenerate (0,0) params (cache path already guards)
        return a / (a + b) >= threshold if (a + b) > 0 else False

    @staticmethod
    def _tilt_to_msg(lam: float) -> tuple[float, float]:
        """Encode signed log-tilt into non-negative (msg_alpha, msg_beta) slots."""
        clamped = max(min(float(lam), 1000.0), -1000.0)
        return (clamped, 0.0) if clamped >= 0.0 else (0.0, -clamped)

    def _claim_prior(self, claim_id: str,
                     run_evidence: dict | None = None) -> tuple[float, float]:
        """Return the (alpha_0, beta_0) source/baseline prior for *claim_id*."""
        ev_map = run_evidence if run_evidence is not None else getattr(
            self, "_active_evidence", None) or self._evidence
        ev = ev_map.get(claim_id)
        if ev:
            return (float(ev[0]), float(ev[1]))
        pc = getattr(self, "_prior_cache", None)
        if pc is not None and claim_id in pc:
            return pc[claim_id]
        return (1.0, 1.0)

    def _claim_incoming_tilts(self, claim_id: str) -> tuple[float, float]:
        """Return (pos_tilt, neg_tilt) summed over all active edges into *claim_id*."""
        tc = getattr(self, "_tilt_cache", None)
        if tc is not None and claim_id in tc:
            return tc[claim_id]
        pos_tilt = 0.0
        neg_tilt = 0.0
        if hasattr(self, "_msg_cache"):
            _in_msgs = getattr(self, "_in_msgs_by_claim", None)
            if _in_msgs is not None:
                _mc = self._msg_cache
                for _k in _in_msgs.get(claim_id, ()):
                    ma, mb = _mc[_k]
                    lam_e = float(ma) - float(mb)
                    if lam_e >= 0.0:
                        pos_tilt += lam_e
                    else:
                        neg_tilt += -lam_e
                _in_backs = getattr(self, "_in_backs_by_claim", None)
                if _in_backs is not None and hasattr(self, "_back_cache"):
                    _bc = self._back_cache
                    for _k in _in_backs.get(claim_id, ()):
                        ma, mb = _bc[_k]
                        lam_e = float(ma) - float(mb)
                        if lam_e >= 0.0:
                            pos_tilt += lam_e
                        else:
                            neg_tilt += -lam_e
            else:
                for (_oid, cid, _rel), (ma, mb) in self._msg_cache.items():
                    if cid == claim_id:
                        lam_e = float(ma) - float(mb)
                        if lam_e >= 0.0:
                            pos_tilt += lam_e
                        else:
                            neg_tilt += -lam_e
                if hasattr(self, "_back_cache"):
                    for (src, _tgt, _rel), (ma, mb) in self._back_cache.items():
                        if src == claim_id:
                            lam_e = float(ma) - float(mb)
                            if lam_e >= 0.0:
                                pos_tilt += lam_e
                            else:
                                neg_tilt += -lam_e
        return (pos_tilt, neg_tilt)

    def _cavity_mean(self, claim_id: str, own_msg: tuple[float, float],
                     run_evidence: dict | None = None) -> float:
        """Exact Tilted-Beta cavity mean E[c_{claim \\ factor}] on [0, 1]."""
        clamped = getattr(self, "_clamped_boundary", None)
        nc = getattr(self, "_node_cache", None)
        own_lam = float(own_msg[0]) - float(own_msg[1])
        if clamped and claim_id in clamped and nc is not None and claim_id in nc:
            cc = getattr(self, "_clamped_cavity_cache", None)
            cc_key = (claim_id, own_lam)
            if cc is not None and cc_key in cc:
                return cc[cc_key]
            a_c, b_c = nc[claim_id]
            mean_c = a_c / (a_c + b_c) if (a_c + b_c) > 0 else 0.5
            if abs(own_lam) < 1e-12:
                if cc is not None:
                    cc[cc_key] = mean_c
                return mean_c
            # Remove this cut edge's own tilt from the clamped boundary marginal
            # so bidirectional cut edges in scenario() match run() without echo.
            pos_tot, neg_tot = self._claim_incoming_tilts(claim_id)
            n_q = max(self.n_quad, 12)
            if pos_tot > 0.0 or neg_tot > 0.0:
                a0, b0 = self._claim_prior(claim_id, run_evidence)
                m_full = tilted_beta_mean(a0, b0, pos_tot - neg_tot, n_quad=n_q)
                if abs(m_full - mean_c) < 1e-3:
                    m_cav = tilted_beta_mean(
                        a0, b0, (pos_tot - neg_tot) - own_lam, n_quad=n_q)
                    if cc is not None:
                        cc[cc_key] = m_cav
                    return m_cav
            m_cav = tilted_beta_mean(a_c, b_c, -own_lam, n_quad=n_q)
            if cc is not None:
                cc[cc_key] = m_cav
            return m_cav
        pos_tot, neg_tot = self._claim_incoming_tilts(claim_id)
        # Untouched node with pinned committed belief (e.g. scenario fallback),
        # explicit run_evidence override, or direct graph-mode read:
        if pos_tot == 0.0 and neg_tot == 0.0 and abs(own_lam) < 1e-12:
            _sc_touched = getattr(self, "_scenario_touched", None)
            if (_sc_touched is not None and claim_id not in _sc_touched
                    and nc is not None and claim_id in nc):
                # #15199: untouched scenario node carries fallback[claim_id]
                # (constructor_priors > committed posterior > ep) in _node_cache.
                a, b = nc[claim_id]
                return a / (a + b) if (a + b) > 0 else 0.5
            ev = (run_evidence if run_evidence is not None
                  else getattr(self, "_active_evidence", None))
            if ev and claim_id in ev:
                a, b = ev[claim_id]
                return a / (a + b) if (a + b) > 0 else 0.5
            if nc is not None and claim_id in nc:
                a, b = nc[claim_id]
                return a / (a + b) if (a + b) > 0 else 0.5
            a, b = self._read_node(claim_id)
            return a / (a + b) if (a + b) > 0 else 0.5
        cav_lam = (pos_tot - neg_tot) - own_lam
        a0, b0 = self._claim_prior(claim_id, run_evidence)
        return tilted_beta_mean(a0, b0, cav_lam, n_quad=max(self.n_quad, 12))

    @staticmethod
    def _is_me_clique_factor(factor: tuple) -> bool:
        """True for a pairwise bidirectional mutuallyExclusive NAND factor."""
        _op_id, op_type, input_ids, _weight, label, direction = factor
        if op_type != "NAND" or label != "mutuallyExclusive" or len(input_ids) != 2:
            return False
        fwd, bwd = direction_flows(direction)
        return fwd and bwd

    @staticmethod
    def _canonical_factor_key(factor: tuple) -> tuple:
        """A storage-order-independent sort key for one factor (#16404).

        The scenario's arithmetic is float and its factor order is permuted by
        a seeded shuffle, so the SAME decision must hand the shuffle the SAME
        input list whichever store answered: a FalkorDB scan order and a
        record-hydrated overlay order are not comparable, and summing messages
        in two different orders moved the posterior by ~4e-9 (#16404's parity
        arm measured exactly that on a mixed resident/overlay boundary).

        Every element is a type-tagged repr — the same trick `scope_key` uses
        (see its comment) — so a mixed-type id (`1` vs `"1"`) cannot collide
        and leave the tie to fall back on the store's own order, and two keys
        that compare equal are the same row twice.
        """
        op_id, op_type, input_ids, weight, label, direction = factor
        def tag(value):
            return f"{type(value).__name__}:{value!r}"
        return (tag(op_id), tuple(tag(i) for i in input_ids), tag(op_type),
                float(weight), tag(label), tag(direction))

    def _prepare_factors(self, factors: list[tuple]) -> tuple[list, list]:
        """Clear disabled factors before any neighbour reads a cached message.

        A zero weight has a flat potential. Damping the old message toward zero
        would still influence the first pass, as would skipping the factor.
        Keep the affected claims in the solve so their posteriors update too.
        """
        regular, exclusive = [], []
        for factor in factors:
            op_id, op_type, inputs, weight, _label, direction = factor
            if weight != 0.0:
                (exclusive if self._is_me_clique_factor(factor) else regular).append(factor)
                continue
            if len(inputs) < 2:
                continue
            slot = mechanism_rel_type(op_type)
            fwd, bwd = direction_flows(direction)
            if fwd:
                for target in inputs[1:]:
                    self._write_message(op_id, target, 0.0, 0.0, slot)
            if bwd:
                if len(inputs) == 2 and op_id == inputs[0]:
                    self._write_back_message(op_id, inputs[1], 0.0, 0.0, slot)
                else:
                    self._write_message(op_id, inputs[0], 0.0, 0.0, slot)
        return regular, exclusive

    def _update_mutually_exclusive_factors(
        self, me_factors: list[tuple],
        run_evidence: dict | None = None,
    ) -> None:
        """Scale-safe O(N) Noisy-OR rival competition for mutuallyExclusive sets.

        For each option i with rival edges {(op_m, rival_m, w_m)}:
          W_i = max_m w_m
          P_rival(i) = 1 - prod_m (1 - clamp((w_m / W_i) * mu_{rival_m \\ op_m}, 0, 1))
          total_neg(i) = W_i * P_rival(i)  in [0, W_i]

        Reduces identically to binary NAND (-w * mu_rival) for N=2, scales
        monotonically for unargued ties (10-way tie < 2-way tie), and stays
        strictly bounded by W_i so any number of unargued filler options can
        never crush a genuinely supported winner.
        """
        if not me_factors:
            return
        by_target: dict[str, list[tuple[str, str, float]]] = {}
        for op_id, _op_type, input_ids, weight, _label, _direction in me_factors:
            id_a, id_b = input_ids
            by_target.setdefault(id_a, []).append((op_id, id_b, float(weight)))
            by_target.setdefault(id_b, []).append((op_id, id_a, float(weight)))
        # Pass 1 (Jacobi): compute all cavity means and raw target tilts before
        # mutating any message cache, ensuring exact symmetry across rivals and
        # zero stale-cache mismatch between paired edges.
        d = self.damping
        pending_writes: list[tuple[bool, str, str, str, tuple[float, float],
                                   tuple[float, float], float]] = []
        for claim_id, rivals in by_target.items():
            w_max = max((w for _oid, _rid, w in rivals), default=0.0)
            if w_max <= 0.0:
                continue
            rival_entries: list[tuple[str, str, float, float]] = []
            surv = 1.0
            for op_id, rival_id, w in rivals:
                direct = (op_id == rival_id)
                old_to_rival = (
                    self._read_back_message(rival_id, claim_id, "NAND")
                    if direct
                    else self._read_message(op_id, rival_id, "NAND")
                )
                mu_r = self._cavity_mean(rival_id, old_to_rival, run_evidence)
                p_eff = min(max((w / w_max) * mu_r, 0.0), 1.0)
                surv *= (1.0 - p_eff)
                rival_entries.append((op_id, rival_id, w, mu_r))
            total_neg = w_max * (1.0 - surv)
            shares = [w * mu_r for _oid, _rid, w, mu_r in rival_entries]
            total_share = sum(shares)
            n_r = len(rival_entries)
            for (op_id, rival_id, _w, _mu_r), share in zip(
                    rival_entries, shares, strict=True):
                frac = (share / total_share) if total_share > 1e-12 else (1.0 / n_r)
                raw_lam = -total_neg * frac
                raw_msg = self._tilt_to_msg(raw_lam)
                direct = (op_id == claim_id)
                old_msg = (
                    self._read_back_message(claim_id, rival_id, "NAND")
                    if direct
                    else self._read_message(op_id, claim_id, "NAND")
                )
                old_lam = float(old_msg[0]) - float(old_msg[1])
                damped_lam = d * raw_lam + (1.0 - d) * old_lam
                damped_msg = self._tilt_to_msg(damped_lam)
                scale = max(abs(raw_lam), abs(old_lam), 1.0)
                pending_writes.append(
                    (direct, op_id, claim_id, rival_id, damped_msg, raw_msg, scale)
                )
        # Pass 2: commit damped messages + record per-pass scales.
        _pass_scales = getattr(self, "_pass_scales", None)
        for direct, op_id, claim_id, rival_id, damped_msg, raw_msg, scale in pending_writes:
            if _pass_scales is not None:
                _sc_key = (op_id, claim_id)
                _pass_scales[_sc_key] = max(_pass_scales.get(_sc_key, 1.0), scale)
            if direct:
                self._write_back_message(
                    claim_id, rival_id, *damped_msg, "NAND",
                    raw=raw_msg, scale=scale)
            else:
                self._write_message(
                    op_id, claim_id, *damped_msg, "NAND",
                    raw=raw_msg, scale=scale)

    def _update_factor(self, op_id: str, op_type: str,
                       input_ids: list[str], weight: float = 1.0,
                       label: str | None = None,
                       direction: str = "bidirectional") -> None:
        if len(input_ids) < 2:
            return
        if len(input_ids) > 2:
            return self._update_nary_factor(op_id, op_type, input_ids, weight, label, direction)

        fwd, bwd = direction_flows(direction)
        if not (fwd or bwd):
            return

        id_a, id_b = input_ids
        direct = (op_id == id_a)
        _slot = mechanism_rel_type(op_type)

        old_a = (
            self._read_back_message(id_a, id_b, _slot)
            if direct
            else self._read_message(op_id, id_a, _slot)
        )
        old_b = self._read_message(op_id, id_b, _slot)

        # Tilted-Beta EP message update (#16507, #12067, ONTOLOGY v3.47 §8):
        #   - IMPL (support):   +w * mu_{source \ factor}  (lifts only; disproven -> 0)
        #   - NAND (attack):    -w * mu_{source \ factor}  (exact symmetric dual)
        #   - coherence (1-way): -w * max(0, 1 - 2*mu_{req \ factor})  (neutral >= 50%)
        #   - coherence (<->):  +w * (mu_{partner \ factor} - 0.5)     (neutral at 50%)
        mu_a = self._cavity_mean(id_a, old_a) if fwd else 0.5
        mu_b = self._cavity_mean(id_b, old_b) if bwd else 0.5

        w = float(weight)
        if op_type == "NAND":
            raw_lam_b = -w * mu_a
            raw_lam_a = -w * mu_b
        elif op_type == "coherence":
            if fwd and bwd:
                raw_lam_b = w * (mu_a - 0.5)
                raw_lam_a = w * (mu_b - 0.5)
            else:
                raw_lam_b = -w * max(0.0, 1.0 - 2.0 * mu_a)
                raw_lam_a = -w * max(0.0, 1.0 - 2.0 * mu_b)
        else:
            # IMPL (support)
            raw_lam_b = w * mu_a
            raw_lam_a = w * mu_b

        raw_a = self._tilt_to_msg(raw_lam_a)
        raw_b = self._tilt_to_msg(raw_lam_b)

        old_lam_a = float(old_a[0]) - float(old_a[1])
        old_lam_b = float(old_b[0]) - float(old_b[1])
        d = self.damping
        damped_a = self._tilt_to_msg(d * raw_lam_a + (1.0 - d) * old_lam_a)
        damped_b = self._tilt_to_msg(d * raw_lam_b + (1.0 - d) * old_lam_b)

        scale_a = max(abs(raw_lam_a), abs(old_lam_a), 1.0)
        scale_b = max(abs(raw_lam_b), abs(old_lam_b), 1.0)
        _pass_scales = getattr(self, "_pass_scales", None)
        if _pass_scales is not None:
            for _cid, _sc in ((id_a, scale_a), (id_b, scale_b)):
                _sc_key = (op_id, _cid)
                _pass_scales[_sc_key] = max(_pass_scales.get(_sc_key, 1.0), _sc)

        if fwd:
            self._write_message(op_id, id_b, *damped_b, _slot,
                                raw=raw_b, scale=scale_b)
        if bwd:
            if direct:
                self._write_back_message(id_a, id_b, *damped_a, _slot,
                                         raw=raw_a, scale=scale_a)
            else:
                self._write_message(op_id, id_a, *damped_a, _slot,
                                    raw=raw_a, scale=scale_a)

    def _update_nary_factor(self, op_id: str, op_type: str,
                            input_ids: list[str], weight: float = 1.0,
                            label: str | None = None,
                            direction: str = "bidirectional") -> None:
        n = len(input_ids)
        if n < 2:
            return
        fwd, bwd = direction_flows(direction)
        mutual = fwd and bwd
        if not (fwd or bwd):
            return
        _slot = mechanism_rel_type(op_type)
        d = self.damping
        w = float(weight)
        _pass_scales = getattr(self, "_pass_scales", None)

        # N-ary mutual NAND (mutuallyExclusive choice set): O(N) Noisy-OR rival
        # competition — exact binary NAND for N=2, bounded in [-w, 0] for any N.
        if op_type == "NAND" and mutual:
            cav_mu = {}
            old_msgs = {}
            for c in input_ids:
                old_c = self._read_message(op_id, c, _slot)
                old_msgs[c] = old_c
                cav_mu[c] = self._cavity_mean(c, old_c)
            for c in input_ids:
                surv = 1.0
                for other in input_ids:
                    if other == c:
                        continue
                    surv *= (1.0 - min(max(cav_mu[other], 0.0), 1.0))
                raw_lam = -w * (1.0 - surv)
                raw_msg = self._tilt_to_msg(raw_lam)
                old_lam = float(old_msgs[c][0]) - float(old_msgs[c][1])
                damped_msg = self._tilt_to_msg(d * raw_lam + (1.0 - d) * old_lam)
                scale = max(abs(raw_lam), abs(old_lam), 1.0)
                if _pass_scales is not None:
                    _pass_scales[(op_id, c)] = max(_pass_scales.get((op_id, c), 1.0), scale)
                self._write_message(op_id, c, *damped_msg, _slot,
                                    raw=raw_msg, scale=scale)
            return

        # N-ary mutual coherence (<->): symmetric clique matching _factor_pairs,
        # order-invariant, neutral when all partners sit at 50%, bounded in [-w/2, +w/2].
        if op_type == "coherence" and mutual:
            cav_mu = {}
            old_msgs = {}
            for c in input_ids:
                old_c = self._read_message(op_id, c, _slot)
                old_msgs[c] = old_c
                cav_mu[c] = self._cavity_mean(c, old_c)
            denom = float(n - 1)
            for c in input_ids:
                avg_delta = sum(
                    cav_mu[other] - 0.5 for other in input_ids if other != c
                ) / denom
                raw_lam = w * avg_delta
                raw_msg = self._tilt_to_msg(raw_lam)
                old_lam = float(old_msgs[c][0]) - float(old_msgs[c][1])
                damped_msg = self._tilt_to_msg(d * raw_lam + (1.0 - d) * old_lam)
                scale = max(abs(raw_lam), abs(old_lam), 1.0)
                if _pass_scales is not None:
                    _pass_scales[(op_id, c)] = max(_pass_scales.get((op_id, c), 1.0), scale)
                self._write_message(op_id, c, *damped_msg, _slot,
                                    raw=raw_msg, scale=scale)
            return

        # Star topology (IMPL, coherence, or directed NAND): source=input_ids[0],
        # targets=input_ids[1:]. Each pair evaluated cleanly from current cavity
        # means; scale 1/(n-1) conserves total factor pull across star leaves.
        src = input_ids[0]
        targets = input_ids[1:]
        star_scale = 1.0 / (n - 1)
        old_src = self._read_message(op_id, src, _slot)
        mu_src = self._cavity_mean(src, old_src) if fwd else 0.5
        acc_src = 0.0
        for tgt in targets:
            old_tgt = self._read_message(op_id, tgt, _slot)
            mu_tgt = self._cavity_mean(tgt, old_tgt) if bwd else 0.5
            if op_type == "NAND":
                lam_tgt = -w * mu_src * star_scale
                lam_src = -w * mu_tgt * star_scale
            elif op_type == "coherence":
                if mutual:
                    lam_tgt = w * (mu_src - 0.5) * star_scale
                    lam_src = w * (mu_tgt - 0.5) * star_scale
                else:
                    lam_tgt = -w * max(0.0, 1.0 - 2.0 * mu_src) * star_scale
                    lam_src = -w * max(0.0, 1.0 - 2.0 * mu_tgt) * star_scale
            else:
                lam_tgt = w * mu_src * star_scale
                lam_src = w * mu_tgt * star_scale
            if fwd:
                old_lam_t = float(old_tgt[0]) - float(old_tgt[1])
                damped_t = self._tilt_to_msg(d * lam_tgt + (1.0 - d) * old_lam_t)
                scale_t = max(abs(lam_tgt), abs(old_lam_t), 1.0)
                if _pass_scales is not None:
                    _pass_scales[(op_id, tgt)] = max(_pass_scales.get((op_id, tgt), 1.0), scale_t)
                self._write_message(op_id, tgt, *damped_t, _slot,
                                    raw=self._tilt_to_msg(lam_tgt),
                                    scale=scale_t)
            elif old_tgt != (0.0, 0.0):
                self._write_message(op_id, tgt, 0.0, 0.0, _slot)
            if bwd:
                acc_src += lam_src
        if bwd:
            old_lam_s = float(old_src[0]) - float(old_src[1])
            damped_s = self._tilt_to_msg(d * acc_src + (1.0 - d) * old_lam_s)
            scale_s = max(abs(acc_src), abs(old_lam_s), 1.0)
            if _pass_scales is not None:
                _pass_scales[(op_id, src)] = max(_pass_scales.get((op_id, src), 1.0), scale_s)
            self._write_message(op_id, src, *damped_s, _slot,
                                raw=self._tilt_to_msg(acc_src),
                                scale=scale_s)
        elif old_src != (0.0, 0.0):
            self._write_message(op_id, src, 0.0, 0.0, _slot)

    def _update_claim_posterior(self, claim_id: str,
                                 run_evidence: dict | None = None) -> None:
        # Tilted-Beta posterior (#16507, ONTOLOGY v3.47):
        #   p(c) ∝ Beta(c; alpha_0, beta_0) * exp((pos_tilt - neg_tilt) * c)
        # Positive and negative incoming tilts are accumulated separately so
        # exact cancellation (net_tilt == 0) preserves the prior mean identically
        # while conflict = min(pos_tilt, neg_tilt) separates debate from ignorance.
        a0, b0 = self._claim_prior(claim_id, run_evidence)
        pos_tilt = 0.0
        neg_tilt = 0.0
        if hasattr(self, "_msg_cache"):
            _in_msgs = getattr(self, "_in_msgs_by_claim", None)
            if _in_msgs is not None:
                _mc = self._msg_cache
                for _k in _in_msgs.get(claim_id, ()):
                    ma, mb = _mc[_k]
                    lam_e = float(ma) - float(mb)
                    if lam_e >= 0.0:
                        pos_tilt += lam_e
                    else:
                        neg_tilt += -lam_e
                _in_backs = getattr(self, "_in_backs_by_claim", None)
                if _in_backs is not None and hasattr(self, "_back_cache"):
                    _bc = self._back_cache
                    for _k in _in_backs.get(claim_id, ()):
                        ma, mb = _bc[_k]
                        lam_e = float(ma) - float(mb)
                        if lam_e >= 0.0:
                            pos_tilt += lam_e
                        else:
                            neg_tilt += -lam_e
            else:
                for (_oid, cid, _rel), (ma, mb) in self._msg_cache.items():
                    if cid == claim_id:
                        lam_e = float(ma) - float(mb)
                        if lam_e >= 0.0:
                            pos_tilt += lam_e
                        else:
                            neg_tilt += -lam_e
                if hasattr(self, "_back_cache"):
                    for (src, _tgt, _rel), (ma, mb) in self._back_cache.items():
                        if src == claim_id:
                            lam_e = float(ma) - float(mb)
                            if lam_e >= 0.0:
                                pos_tilt += lam_e
                            else:
                                neg_tilt += -lam_e
        else:
            for rel in ("IMPL", "NAND"):
                rows = _ro_query(self.g)(
                    f"MATCH (o:Point)-[r:{rel}]->(c) "
                    f"WHERE {epistemic_disjunction('c')} AND c.id = $cid "
                    "RETURN coalesce(r.msg_alpha,0.0), coalesce(r.msg_beta,0.0)",
                    params={"cid": claim_id},
                ).result_set
                for ma, mb in rows:
                    lam_e = float(ma) - float(mb)
                    if lam_e >= 0.0:
                        pos_tilt += lam_e
                    else:
                        neg_tilt += -lam_e
                rows = _ro_query(self.g)(
                    f"MATCH (a:Point)-[r:{rel}]->(b) "
                    "WHERE a.id = $cid "
                    f"AND {epistemic_disjunction('b')} "
                    "AND coalesce(r.direction, 'bidirectional') IN "
                    "['bidirectional', '<->', '<-'] "
                    "RETURN coalesce(r.back_msg_alpha,0.0), coalesce(r.back_msg_beta,0.0)",
                    params={"cid": claim_id},
                ).result_set
                for ma, mb in rows:
                    lam_e = float(ma) - float(mb)
                    if lam_e >= 0.0:
                        pos_tilt += lam_e
                    else:
                        neg_tilt += -lam_e

        net_lam = pos_tilt - neg_tilt
        conflict = min(pos_tilt, neg_tilt)
        if hasattr(self, "_tilt_cache"):
            self._tilt_cache[claim_id] = (pos_tilt, neg_tilt)
        if hasattr(self, "_conflict_cache"):
            self._conflict_cache[claim_id] = (conflict, pos_tilt, neg_tilt)
        else:
            self._direct_conflict = {claim_id: (conflict, pos_tilt, neg_tilt)}
        m1, m2 = tilted_beta_moments(
            a0, b0, net_lam, n_quad=max(self.n_quad, 12))
        alpha, beta = moments_to_beta(m1, m2)
        self._write_node(claim_id, alpha, beta)

    # ── Affected subgraph extraction ──────────────────────────────

    def _affected_claims(self, operator_ids: list[str],
                         max_hops: int | None = 2,
                         include_draft: bool = False) -> set[str]:
        """Affected claims for a run, seeded from operator and/or point ids.

        Seeds may be operator ids (legacy) or plain point ids (#888 W5): a
        plain-point seed discovers operator-less direct edges in both
        directions (an operator-less edge is a factor shared by BOTH of its
        endpoints) AND its operator-mediated neighborhood, so seeding a claim
        runs every factor it participates in.

        max_hops: expansion depth. int k = k BFS hops (current semantics);
        None = unbounded — expand until the frontier is empty (the full
        connected subgraph from the seeds, #395 delta A). The unbounded
        regime carries a degeneration guard (per-hop frontier cap + affected
        ≈ full-graph detection) so the interactive path never expands
        unboundedly; when the guard fires, `self._last_truncated` is set and
        the collected (truncated) set is returned.

        With include_draft=False (default, #780): draft target claims are
        excluded, draft operator nodes are skipped as sources, and the BFS
        expansion never hops through draft claims — a draft-connected
        operator must change NO live claim's posterior.

        Membership contract (#5566): every claim admitted here is a
        FACTOR PARTICIPANT. Operator-mediated admissions are operator
        INPUTS — the targets of an operator's outgoing `IMPL`/`NAND` edge,
        the direction `_affected_factors` reads; direct-edge admissions are
        the endpoints of an operator-less `IMPL`/`NAND` edge (#888 W5). A
        structural predicate (`related`, `aboutSubject`, `memberOf`, the
        §3.9 set) or a reverse-only `IMPL` such as the mitigation back-link
        `(m)-[:IMPL]->(op)` forms no factor, so it must never admit a claim:
        otherwise `_update_claim_posterior` would recompute that node from
        empty natural parameters as `Beta(1,1)` and discard its persisted
        prior. This is the neutral-link rule (#5025, ONTOLOGY §3.9/§8).
        #9269: an OPERATOR-SHAPED node is not a claim, so every
        operator-mediated arm applies `_non_operator` to the far endpoint — the
        same absence-or-false predicate the #9063 calibration gate's universe
        uses. Without it, `is_operator = true` (and any out-of-contract
        spelling such as the string `'false'`) was admitted, consumed as a
        factor input and STAMPED with a posterior while the gate saw nothing to
        demand a prior of (the #7478 class). The filter is absence-or-false,
        NOT `op_type IS NULL`: the hybrid `op_type` shape and the legacy
        property-absent Point are claims and stay admitted. The operator-less
        DIRECT-EDGE arms are deliberately not unified with it — see
        `_non_operator`.
        KNOWN EXCEPTION, not fixed here: a factor with fewer than 2
        PARTICIPATING inputs (draft/terminal inputs are stripped before
        `_update_factor`, and a unidirectional operator whose source was
        stripped is skipped entirely) no-ops, so an admitted input can still
        reach `_update_claim_posterior` with no message and be recomputed as
        `Beta(1,1)` — #5566's second half, owner-reserved (belief model,
        DECISION-LEDGER §22). #9269 adds a new TRIGGER for that pre-existing
        behaviour, named rather than left implicit: an operator whose only
        other input was OPERATOR-SHAPED now has one participating input, so its
        factor is SKIPPED — recorded as `degenerate`, or as `source_stripped`
        when the shaped input held the NON-bidirectional source slot — and
        reported through `_last_skipped_factors` (#6105). A bidirectional
        operator that merely DEGRADES (3+ inputs → 2) leaves no record and no log
        line: it still runs, on the surviving inputs.
        ⚠️ What the surviving claim then reads is NOT necessarily Beta(1,1): a
        skipped factor does not zero the messages a PREVIOUS run persisted on
        its input edges, and `_load_cache` loads every `(o)-[r:IMPL|NAND]->(c)`
        message whose `c` is affected whether or not that pair is still a
        factor — so on a graph that already ran the pre-fix code, a stale
        message keeps moving the surviving claim (measured: with a persisted
        `msg_alpha 5.0` on the now-skipped edge, the claim reads posterior
        7.01/2.11 = 0.769 instead of 2.22/2.22 = 0.500). That is PRE-EXISTING for
        every stripped-input trigger (drafts #780, terminal #2422) and is filed
        as its own residual rather than fixed here: zeroing an edge's messages
        is a journaled write with its own invalidation semantics, not a
        docstring. Likewise, posteriors a PRE-FIX run already stamped on an
        operator-shaped node are not cleared by this filter — nothing consumes
        those nodes any more, so nothing will ever recompute them.
        """
        live_c = _live_only("c.status", include_draft)
        live_o = _live_only("o.status", include_draft)
        live_a = _live_only("a.status", include_draft)
        live_b = _live_only("b.status", include_draft)
        affected: set[str] = set()
        # #7902: resolve the seeds' labels in ONE batched sweep per epistemic
        # label, then BATCH both expansion queries per label — a per-seed loop
        # costs ~3 queries per dirty root, which the #395 interactive-latency
        # budget cannot afford on a 40-claim zone.
        #
        # Every DISTINCT seed must expand. Its pre-BFS 1-hop neighbourhood
        # (operator-less direct edges + `_live_neighbors`) is reach that
        # consumes no BFS hop, so skipping a seed that an earlier seed merely
        # REACHED drops a level the `max_hops`-capped BFS cannot make up —
        # `affected` would become a strict subset of `_window_closure`
        # (#6597: coverage 0.75-0.875 on a direct chain). Batching, not
        # skipping, is what buys the budget back.
        seed_ids = list(dict.fromkeys(operator_ids))
        seed_meta: dict[str, tuple[str, bool, str | None]] = {}
        unresolved = list(seed_ids)
        for _label in EPISTEMIC_LABELS:
            if not unresolved:
                break
            # A node carries exactly one epistemic label, so the first label
            # in EPISTEMIC_LABELS order that resolves wins — the same
            # stop-at-first result as the per-seed sweep.
            # #6211: the whole SEED PHASE is hop 0 and is typed: these queries'
            # operand is the caller's full seed set (2,073 ids in the issue's
            # measurement), so they are the FIRST place a dense graph aborts on
            # the engine's query timeout — before the BFS loop makes a hop.
            rows = self._hop_query(
                f"MATCH (n:{_label}) WHERE n.id IN $ids "
                "RETURN n.id, (n.is_operator = true), n.status",
                {"ids": unresolved}, hop=0,
                phase="seed_lookup", frontier_size=len(unresolved),
            )
            for sid, is_op, status in rows:
                seed_meta[sid] = (_label, bool(is_op), status)
            unresolved = [s for s in unresolved if s not in seed_meta]
        # A seed that resolved to no epistemic label contributes nothing,
        # matching the pre-widening Point probe.

        op_seeds = [s for s in seed_ids if seed_meta.get(s, ("", False, None))[1]]
        plain_by_label: dict[str, list[str]] = {}
        for s in seed_ids:
            meta = seed_meta.get(s)
            if meta is None or meta[1]:
                continue
            plain_by_label.setdefault(meta[0], []).append(s)

        if op_seeds:
            # Operator seeds — legacy behavior: follow outgoing edges to the
            # operator's inputs (the operator's factor). Draft operators and
            # draft target claims are excluded (#780). #7853: the input may
            # be any epistemic label.
            conds = [epistemic_disjunction("c"), _non_operator("c")]
            if live_c:
                conds.append(live_c)
            if live_o:
                conds.append(live_o)
            rows = self._hop_query(
                "MATCH (o:Point)-[r:IMPL|NAND]->(c) "
                "WHERE o.id IN $oids AND " + " AND ".join(conds) + " "
                "RETURN DISTINCT c.id, o.label",
                {"oids": op_seeds}, hop=0,
                phase="seed_operators", frontier_size=len(op_seeds),
            )
            for _cid, _op_label in rows:
                if _is_definitional_measurement_predicate(_op_label):
                    continue
                affected.add(_cid)

        for _label, group in plain_by_label.items():
            # Plain seeds (#888 W5): direct edges in BOTH directions (an
            # operator-less edge is a factor shared by its endpoints), plus
            # each seed's operator-mediated neighborhood so a seed whose only
            # connections are operator-mediated still runs its incident
            # factors. Draft endpoints are excluded (#780) — a draft seed runs
            # nothing. #7902: the seed may be any epistemic label, so the
            # resolved label anchors the id index here and narrows the
            # traversal position below.
            conds = ["b.id <> a.id", epistemic_disjunction("b")]
            if live_b:
                conds.append(live_b)
            if live_a:
                conds.append(live_a)
            rows = self._hop_query(
                f"MATCH (a:{_label}) WHERE a.id IN $ids "
                # Spelled out, not `+ _EP_ANCHOR_BARRIER +`: the rail cannot
                # resolve the constant (see the comment above it) — #6976.
                "WITH * "
                "MATCH (a)-[r:IMPL|NAND]-(b) "
                "WHERE " + " AND ".join(conds) + " "
                # #3139/#3154: index-independent non-operator predicate
                # (a bare `= false` is emptied by a GRAPH.COPY'd index).
                "AND (b.is_operator IS NULL OR b.is_operator = false) "
                "AND b.op_type IS NULL "
                "RETURN DISTINCT b.id, r.label",
                {"ids": group}, hop=0,
                phase="seed_direct_edge", frontier_size=len(group),
            )
            for _bid, _pred in rows:
                if _is_definitional_measurement_predicate(_pred):
                    continue
                affected.add(_bid)
            live_group = [
                s for s in group
                if not (seed_meta[s][2] == "draft" and not include_draft)
            ]
            if live_group:
                affected.update(self._live_neighbors_many(
                    live_group, include_draft, label=_label))

        if affected and (max_hops is None or max_hops > 0):
            frontier = list(affected)
            hops = 0
            while frontier:
                if max_hops is not None and hops >= max_hops:
                    break
                hops += 1
                # Degeneration guard (#395): in the UNBOUNDED regime, stop
                # expanding before the next hop when the closure is ≈ the
                # whole graph (size bound) or a single hop would explode the
                # frontier on an already-large graph (growth bound). The
                # guard NEVER aborts the run — it proceeds with the collected
                # (truncated) set; the diagnostic travels via _last_truncated.
                # Both bounds are gated on graph SIZE (P3 note): a legitimately
                # dense 10-50 claim zone in a small graph must stay EXACT — a
                # real closure is never truncated.
                if max_hops is None:
                    total = self._graph_claim_count()
                    if (total >= _EP_GUARD_MIN_GRAPH_CLAIMS
                            and len(affected) >= _EP_GUARD_FULL_GRAPH_FRACTION * total):
                        self._last_truncated = True
                        logger.warning(
                            "EP affected-subgraph BFS: %d claims ≈ %.0f%% of "
                            "graph (%d claims) — degenerate full-graph closure, "
                            "truncating expansion (max_hops=None guard, #395).",
                            len(affected), 100.0 * len(affected) / total, total,
                        )
                        break
                # Strip drafts from the frontier BEFORE expanding: a draft
                # claim must never propagate to live claims (#780).
                if not include_draft:
                    draft_ids = self._filter_draft_ids(set(frontier), hop=hops)
                    if draft_ids:
                        affected -= draft_ids
                        frontier = [n for n in frontier if n not in draft_ids]
                        if not frontier:
                            break
                new_frontier: list[str] = []
                if frontier:
                    # Per-hop BATCH neighbor expansion (#395 delta A) — kills
                    # the BFS-time N+1 (2 queries per claim) with 2 queries
                    # per hop, preserving the per-claim semantics exactly:
                    # (1) operator-mediated bridges — operator detection and
                    # draft filters match _live_neighbors (#780: draft
                    # operators never bridge, draft targets never admitted;
                    # the include_draft hatch re-includes drafts — and the
                    # operator-detection predicate is IDENTICAL to
                    # _live_neighbors' under both modes so legacy
                    # op_type-only operators bridge consistently at every
                    # hop), and
                    # (2) operator-less direct edges (#888 W5) with the same
                    # live-endpoint filters.
                    # #5566: an operator-mediated bridge is factor-bearing
                    # only in the operator→input DIRECTION (`_affected_factors`
                    # reads `(op)-[:IMPL|NAND]->(input)`). Both hops are
                    # therefore typed AND directed: a reverse-only `IMPL`
                    # (e.g. the mitigation back-link `(m)-[:IMPL]->(op)`)
                    # forms no factor and must not admit its far endpoint.
                    nbr_rows: list = []
                    # #7853: n is the id-anchored frontier — sweep its labels;
                    # the far endpoint m is widened by traversal.
                    # #6211: the barrier keeps the plan anchored on n's id
                    # index; without it the planner scans op:Point and filters
                    # 1.28 M records (see _EP_ANCHOR_BARRIER).
                    for _qn in epistemic_label_queries(
                        "MATCH (n:{label}) WHERE n.id IN $ids "
                        # Literal, not the constant: the rail cannot resolve a
                        # module-level Name (#6976).
                        "WITH * "
                        "MATCH (n)<-[r:IMPL|NAND]-(op:Point)"
                        "-[r2:IMPL|NAND]->(m) "
                        "WHERE m.id <> n.id "
                        f"AND {epistemic_disjunction('m')} "
                        f"AND {_non_operator('m')} "
                        "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
                        f"AND {_live_only('op.status', include_draft)} "
                        f"AND {_live_only('m.status', include_draft)} "
                        "RETURN DISTINCT n.id, m.id, op.label"
                    ):
                        nbr_rows.extend(self._hop_query(
                            _qn, {"ids": list(frontier)}, hop=hops,
                            phase="operator_bridge",
                            frontier_size=len(frontier)))
                    for _nid, mid, _op_pred in nbr_rows:
                        if _is_definitional_measurement_predicate(_op_pred):
                            continue
                        if mid not in affected:
                            affected.add(mid)
                            new_frontier.append(mid)
                    # Operator-less hops (#888 W5): direct IMPL/NAND edges
                    # (operator-mediated hops above). #7902/#7926: WIDENED —
                    # the direct-edge WRITE path admits the four epistemic
                    # labels, so this hop must too, and `_affected_factors`
                    # Batch 3 widens in lockstep so the admitted endpoint
                    # stays a factor participant. The hazard #7853 flagged is
                    # the HALF-widened state (no factor → recompute from empty
                    # natural parameters), never the both-sides widening.
                    # Draft endpoints never propagate (#780).
                    conds = ["b.id <> a.id",
                             epistemic_disjunction("b")]
                    if live_a:
                        conds.append(live_a)
                    if live_b:
                        conds.append(live_b)
                    dir_rows: list = []
                    # #7853: a is the id-anchored frontier — sweep its labels;
                    # b is widened by traversal.
                    # #6211: same barrier as the bridge hop, and for the same
                    # reason (see _EP_ANCHOR_BARRIER). Measured at THIS site the
                    # barrier is redundant — the undirected `(a)-[r]-(b)` form is
                    # already `Node By Index Scan (a:Point)` without it — and it is
                    # kept as the engine-6.0.0 predicate-drop guard (#6976), not as
                    # a cost fix: removing the barrier leaves the plan assertion in
                    # `tests/test_6211_ep_anchor.py` green, while removing the
                    # bridge hop's reddens it.
                    for _qa in epistemic_label_queries(
                        "MATCH (a:{label}) WHERE a.id IN $ids "
                        # Literal, not the constant: the rail cannot resolve a
                        # module-level Name (#6976).
                        "WITH * "
                        "MATCH (a)-[r:IMPL|NAND]-(b) "
                        "WHERE " + " AND ".join(conds) + " "
                        # #3139/#3154: index-independent non-operator form.
                        "AND (a.is_operator IS NULL OR a.is_operator = false) "
                        "AND a.op_type IS NULL "
                        "AND (b.is_operator IS NULL OR b.is_operator = false) "
                        "AND b.op_type IS NULL "
                        "RETURN DISTINCT a.id, b.id, r.label"
                    ):
                        dir_rows.extend(self._hop_query(
                            _qa, {"ids": list(frontier)}, hop=hops,
                            phase="direct_edge",
                            frontier_size=len(frontier)))
                    for _aid, bid, _pred in dir_rows:
                        if _is_definitional_measurement_predicate(_pred):
                            continue
                        if bid not in affected:
                            affected.add(bid)
                            new_frontier.append(bid)
                # Growth bound (max_hops=None only): a single hop producing
                # more than the frontier cap while the graph is already large
                # is explosive-blowup risk, not a legitimately dense zone
                # (a real 10-50 claim hub zone never reaches the cap).
                if (max_hops is None
                        and len(new_frontier) > _EP_GUARD_FRONTIER_CAP):
                    total_graph_claims = self._graph_claim_count()
                    if total_graph_claims >= _EP_GUARD_MIN_GRAPH_CLAIMS:
                        self._last_truncated = True
                        logger.warning(
                            "EP affected-subgraph BFS: frontier of %d new claims "
                            "exceeds cap %d on a %d-claim graph — truncating "
                            "expansion (max_hops=None guard, #395).",
                            len(new_frontier), _EP_GUARD_FRONTIER_CAP,
                            total_graph_claims,
                        )
                        break
                frontier = new_frontier
                if not frontier:
                    break
        # #9275: an id-less claim is UNNAMEABLE, so it is not a claim this run
        # can compute. The admission points above collect `c.id`/`b.id`/`m.id`
        # verbatim from the engine, and a `:Point` written outside the SDK (no
        # writer mints one — every id-binding write path refuses a missing id on
        # its own post-write check) can carry none, so the engine returns a row
        # whose id is NULL and `None` lands in this set. ONE admission arm is
        # reachable: the operator-SEED query (`RETURN DISTINCT c.id`, no id
        # predicate at all). Every other arm compares ids — the operator-bridge
        # hop `m.id <> n.id`, the direct-edge hop and `_live_neighbors_many`
        # `b.id <> a.id` / `m.id <> n.id` — and in Cypher those predicates are
        # NULL, not TRUE, for an id-less endpoint, so the row never arrives.
        # Pinned by `tests/test_6211_ep_anchor.py`, whose fixture keeps an
        # id-less direct-edge endpoint alive in `_affected_factors`.
        #
        # THAT SAME ASYMMETRY is why the node must ALSO be refused at factor
        # assembly (`run()`, below): the hops NULL-drop it, so an operator the
        # selector does NOT seed — a legacy `op_type`-only operator (the selector
        # matches `is_operator = true` only), or one outside the selector's hops —
        # never puts the node in `affected`, yet `_affected_factors` Batch 2
        # collects that operator's inputs verbatim and `_update_factor` then
        # computes a NAMED claim against a phantom `Beta(1, 1)` input.
        #
        # WHY REFUSE HERE rather than order around it. `affected` is not a
        # report: every member is loaded into the node cache, run through its
        # factors, and written back by `WHERE id = $id`. A member that names no
        # node can therefore be neither hydrated nor stamped, and no SDK caller
        # can repair it (`set_point_baseline(None)` names nothing — the #9063
        # gate excludes it for exactly that reason, and that exclusion stays
        # sound only while the run REFUSES such a node rather than admitting it).
        # MEASURED before this guard (origin/main 02e18e752): the `None` rode the
        # set to `dream.py`'s `sorted(affected)` and the pass died with
        # `TypeError: '<' not supported between instances of 'str' and
        # 'NoneType'` AFTER flushing the named claims' posteriors (3.246/1.103 and
        # 3.202/1.040 written, the id-less node left null). A crash that has
        # already written half a pass is not fail-closed, and the caller could
        # not diagnose it — the traceback names a sort, not the graph. So the one
        # place every affected claim is collected refuses, before `_load_cache`
        # and before the run's FIRST write: its caller in `run()` collects this
        # set ahead of the #2884 evidence pre-write — which persists a
        # caller-supplied prior and clears a non-baseline claim's posterior — so
        # that pre-write cannot commit ahead of the refusal (measured before
        # that ordering: a baseline-free claim went `[None, None, None, None]`
        # → `[7.0, 2.0, None, None]` across the raise).
        if None in affected:
            raise self._unaddressable_claim_error("its affected set")
        # Final strip: FAIL-SAFE only — every admission point into `affected`
        # already excludes drafts (seed predicates, _live_neighbors, direct-edge
        # filters); the strip guards the nuclear-risk invariant against future
        # admission-point regressions (#943 review).
        if not include_draft and affected:
            affected -= self._filter_draft_ids(affected)
        return affected

    def _unaddressable_claim_error(self, where: str) -> UnaddressableClaimError:
        """The ONE #9275 refusal message, shared by both collection points.

        Two places can see an id-less claim before any posterior is computed —
        the affected set (operator-seeded admission) and the assembled factor
        inputs (Batch 2/3 collect ids verbatim) — and they must not drift into
        telling a caller two different things about the same graph.
        """
        return UnaddressableClaimError(
            f"EP cannot run: a claim id in {where} is NULL — a "
            ":Point wired as an operator's claim carries no `id`. Such a node "
            "cannot be addressed by EP (every claim is keyed on `id` for "
            "hydration, for message caching and for the posterior write-back), "
            "so it can be neither computed nor stamped, and no SDK caller can "
            "repair it. An id-less claim in the run's AFFECTED SET is refused "
            "even when it only receives and cannot influence a named claim, "
            "because the run answers for every claim it collects; a NULL factor "
            "INPUT is refused only when it occupies a SENDING slot. Refused "
            "before the refusing pass computes or stamps any posterior (#9275) — note that a MULTI-BATCH pass "
            "(``dream_window``/``dream_all``) writes per batch, and the fail-safe "
            "dream inside no-arg ``compute_confidence`` runs BEFORE its exact "
            "run, so an EARLIER batch may already have committed. The offender "
            "is not necessarily a :Point: EP admits all four epistemic labels "
            "(:Point, :Subject, :Object, :Event), and it may be a DIRECT EDGE's "
            "endpoint rather than an operator's claim. Find and repair the "
            "node(s) — ONE NEW id per node, because a single literal would mint "
            "the duplicate-id #7822 / #8879 cross-key shapes; a node that "
            "already carries a second identity key (the ``session_indexer`` "
            "producer mints ``(:Event {eventId})`` with no ``id``; "
            "``_upsert_event`` sets both) needs a DISTINCT id, never a copy of "
            "that key:\n"
            "  MATCH (n) WHERE (n:Point OR n:Subject OR n:Object OR n:Event) "
            "AND n.id IS NULL "
            "RETURN labels(n), id(n), n.pointKind, "
            "left(coalesce(n.content, ''), 80)\n"
            "  -- then give each row its own NEW id, or DETACH DELETE it"
        )

    @staticmethod
    def _factor_pairs(op_type: str, input_ids: list, mutual: bool) -> list[tuple]:
        """The (source, target) pairs an n-ary factor decomposes into.

        ONE definition, read by BOTH `_update_nary_factor` (which computes them)
        and `_null_input_sends` (which must ask whether a NULL sits on either
        end's sending slot) — a guard that re-derived this would drift from what
        it guards (#9275).
        """
        n = len(input_ids)
        if op_type == "IMPL" or not mutual:
            # IMPL is a star: `input_ids[0]` is the source. A one-way NAND too:
            # targets do not attack each other (#795). A ONE-WAY coherence is
            # also a star: `input_ids[0]` is the necessary condition, and a
            # necessary condition does not make its siblings depend on each
            # other. MUTUAL coherence stays a clique (mutual dependence: each is
            # necessary for every other) — the same shape as a mutual NAND, and
            # `_update_nary_factor`'s `is_star` MUST agree with this branch.
            return [(input_ids[0], input_ids[j]) for j in range(1, n)]
        return [(input_ids[i], input_ids[j])
                for i in range(n) for j in range(i + 1, n)]

    @staticmethod
    def _null_input_sends(factor: tuple) -> bool:
        """#9275: can this factor deliver a message FROM a NULL input?

        Mirrors `_update_factor`'s flow handling: it returns before writing when
        `direction_flows` is (False, False), and for a TWO-input factor `fwd`
        writes source→target while `bwd` writes target→source — so only a NULL on
        an enabled SENDING end can move a named claim. A receive-only NULL is
        exempt (measured: it leaves every named posterior identical to the `-`
        case). THIS FUNCTION DECIDES THE FACTOR-INPUT ARM ONLY. The AFFECTED-SET
        arm (`_affected_claims`) is unconditional BY DESIGN and is NOT a false
        refusal of the same kind: a claim inside the run's SCOPE is hydrated,
        run through its factors and written back by id, so an id-less member
        cannot be answered for even when it cannot influence anyone — `main`
        leaves it naively unstamped and returns a run that silently omits a
        claim it collected (measured: named posteriors flushed, the id-less node
        left null). Refusing is the fail-closed answer; influencing a NAMED claim
        is what the factor arm must be precise about. The n-ary arm applies the
        SAME per-endpoint question to the pairs
        `_update_nary_factor` decomposes the factor into (`_factor_pairs`, one
        shared definition): an IMPL or directed-NAND STAR sends `input_ids[0]`
        under `fwd` and each target under `bwd`, while a mutual NAND is a CLIQUE
        in which every member sends. Two earlier arms were false refusals and are
        recorded here as the falsifiers: refusing every 3+-input operator (no
        NULL at all, round 7) and refusing a star `->` whose NULL only receives
        (round 8).
        """
        _op_id, _op_type, input_ids, _weight, _label, direction = factor
        if len(input_ids) < 2:
            return False          # `_update_factor` no-ops below two inputs
        fwd, bwd = direction_flows(direction)
        if not (fwd or bwd):
            return False          # `-`: no confidence transfers at all
        if len(input_ids) > 2:
            # n-ary: ask per PAIR, exactly as `_update_nary_factor` decomposes
            # the star/clique — `fwd` sends the pair's source, `bwd` its target.
            # A star's `->` therefore exempts a NULL at idx >= 1 (it only
            # RECEIVES), while `<-` refuses it (it sends into the source).
            return any((fwd and _a is None) or (bwd and _b is None)
                       for _a, _b in TortoiseEP._factor_pairs(
                           _op_type, input_ids, fwd and bwd))
        id_a, id_b = input_ids
        return (fwd and id_a is None) or (bwd and id_b is None)

    def _graph_claim_count(self) -> int:
        """Claim count in the graph (degeneration-guard sizing, #395).

        Counts CLAIMS only — epistemic nodes (:Point, :Subject, :Object,
        :Event — #7853) with is_operator != true AND op_type IS
        NULL (the projection layer's canonical operator test is
        bool(is_operator or op_type), projection/__init__.py). The guards
        compare this against ``len(affected)``, which holds CLAIM ids, so
        counting all epistemic nodes (claims + operators) made guard A fire at
        50% of nodes on operator-sparse graphs while the component was far
        from fully collected, truncating a genuine closure mid-BFS (#395 code
        review, PR #1273).

        The bound is graph-size-relative: it only gates once the graph has
        enough claims to make a whole-graph closure a cost problem
        (>= _EP_GUARD_MIN_GRAPH_CLAIMS), and a legitimately dense 10-50
        claim zone in a small graph always stays exact. One count query,
        called only in the max_hops=None regime.

        #7853 — this is DELIBERATELY the one epistemic read that is NOT an
        ``epistemic_label_queries`` sweep. It has no id anchor to index
        (``live.py``'s per-label rule is about id-anchored reads), and it must
        count each node ONCE: a node can carry BOTH ``:Point`` and ``:Object``
        (the entity/version-tracking shape — ``sdk.update_point`` probes
        ``MATCH (n:Point:Object {id:$id})``), so SUMMING per-label counts would
        count it twice. An inflated denominator makes the degeneration guard
        fire early and TRUNCATE a genuine closure — which changes the
        posteriors, not merely the cost. The single disjunction query is the
        only form that counts distinct nodes without shipping every id back,
        and one whole-graph count per unbounded-regime hop is the accepted
        price of the widening.

        #6211: typed like every other query of the pass. It counts the WHOLE
        graph, so on a large graph it is not cheap and can be the query the
        engine aborts — pass-level (``hop=None``): there is no hop frontier it
        walks.
        """
        rows = self._hop_query(
            "MATCH (n) "
            f"WHERE {epistemic_disjunction('n')} "
            "AND (n.is_operator IS NULL OR n.is_operator = false) "
            "AND n.op_type IS NULL "
            "RETURN count(n)",
            {}, hop=None, phase="claim_count", frontier_size=None,
        )
        return int(rows[0][0]) if rows and rows[0][0] is not None else 0

    def _filter_draft_ids(self, ids: set[str],
                          hop: int | None = None) -> set[str]:
        """Return the subset of ids whose nodes have status == 'draft' (#780).

        #6211: typed. ``hop`` is the hop that asked (the loop's frontier) or
        ``None`` for the pass-level strips (the seed phase and the final
        fail-safe sweep over the whole affected set).
        """
        if not ids:
            return set()
        rows: list = []
        # #7853: id-anchored — sweep the epistemic labels.
        for _q in epistemic_label_queries(
            "MATCH (n:{label}) WHERE n.id IN $ids AND n.status = 'draft' "
            "RETURN n.id"
        ):
            rows.extend(self._hop_query(
                _q, {"ids": list(ids)}, hop=hop, phase="draft_filter",
                frontier_size=len(ids),
            ))
        draft_ids = {r[0] for r in rows}
        overlay = getattr(self, "_scenario_overlay", None)
        if isinstance(overlay, dict):
            ov_nodes = overlay.get("nodes") or {}
            for cid in ids:
                if cid in draft_ids:
                    continue
                props = ov_nodes.get(cid)
                if isinstance(props, dict) and props.get("status") == "draft":
                    draft_ids.add(cid)
        return draft_ids

    def _live_neighbors_many(self, node_ids: list[str], include_draft: bool,
                             label: str) -> list[str]:
        """Operator-mediated neighborhood hop that never crosses drafts (#780).

        Operator-mediated neighborhood hop for the affected-set expansion —
        the same typed-and-directed narrowing as `_affected_claims` (#5566) —
        with draft exclusion: it excludes hops THROUGH draft operator nodes
        and TO draft endpoints, because a draft-connected operator must change
        NO live claim's posterior, so the affected-set expansion must not
        reach live claims via a draft bridge.

        Only an operator's INPUTS are traversed (#5566): the hop is typed
        `IMPL|NAND` AND directed `(input)<-(op)->(input)`. A structural
        predicate onto an operator is not a belief path, and neither is a
        reverse-only `IMPL` (the mitigation back-link `(m)-[:IMPL]->(op)`) —
        neither forms a factor, so neither may admit its far endpoint into the
        affected set.

        ``node_ids`` (#7902 perf): the BATCHED form. The whole seed group is
        expanded in ONE query per label instead of one query per seed — a
        per-seed loop costs the #395 interactive-latency budget N queries on
        an N-dirty-root zone, and it is also why the expansions are batched
        rather than SKIPPED: skipping a seed an earlier seed merely REACHED
        would drop its neighbours from the pre-BFS set (#6597).

        ``label`` (#7902 perf): the nodes' already-resolved epistemic label —
        the hop runs ONCE on it. The caller resolves the label when it builds
        the seed group, so there is no four-label sweep here.
        """
        if not node_ids:
            return []
        # #7853/#7902: m (the far endpoint) may be any epistemic label —
        # widened by traversal. The id-anchored n uses the resolved label when
        # known, else sweeps the four labels.
        template = (
            "MATCH (n:{label}) WHERE n.id IN $ids "
            # Literal, not the constant: the rail cannot resolve a
            # module-level Name (#6976).
            "WITH * "
            "MATCH (n)<-[r:IMPL|NAND]-(op:Point)"
            "-[r2:IMPL|NAND]->(m) "
            "WHERE m.id <> n.id "
            f"AND {epistemic_disjunction('m')} "
            # #9269: an operator-shaped far endpoint is not a claim — the SAME
            # filter the direct-edge hops below already carry.
            f"AND {_non_operator('m')} "
            "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
            f"AND {_live_only('op.status', include_draft)} "
            f"AND {_live_only('m.status', include_draft)} "
            "RETURN DISTINCT m.id, op.label"
        )
        queries = [template.replace("{label}", label)]
        rows: list = []
        for _q in queries:
            # #6211: this is the SEED neighbourhood — the expansion that runs
            # before the BFS loop makes its first hop (hop index 0). It is the
            # same two-hop pattern, so it is the same failure: on a dense graph
            # it is the FIRST query that can exceed the engine's query timeout.
            rows.extend(self._hop_query(
                _q, {"ids": list(node_ids)}, hop=0,
                phase="seed_neighbourhood", frontier_size=len(node_ids)))
        return [r[0] for r in rows
                if not _is_definitional_measurement_predicate(r[1])]

    def _affected_factors(self, affected_claims: set[str],
                          include_draft: bool = False,
                          skipped: list[dict] | None = None,
                          present_labels: list[str] | None = None
                          ) -> list[tuple[str, str, list[str], float, str | None, str]]:
        """Extract EP factors from the affected claims subgraph.

        Three batch queries replace the original per-claim N+1 pattern (#400 follow-up):
        1. Single query for all operators connected to any affected claim.
        2. Single query for all inputs of those operators, ordered by idx.
        3. Single query for operator-less direct edges between plain Points
           (binary factors keyed on the source endpoint, #888 W5).

        Semantics are preserved: same affected set, same factor list, same
        ordering guarantees (source idx=0 first for directional IMPL).

        With include_draft=False (default, #780): draft operators never feed
        factors, draft ids are stripped from input_ids, and draft endpoints
        never form direct-edge factors. An operator whose live inputs drop
        below 2 becomes degenerate and is skipped — the SVBP-path convention.

        ``skipped`` (#6105) is an optional SINK: every factor this call drops
        (degenerate, a directional operator whose idx-0 source was stripped, or
        — #2351 — a DERIVED over ASSERTED factor whose every leg the claim-class
        override guard blocked) appends one structured record to it —
        ``operator_id``, ``op_type``, ``reason``, ``participating_inputs`` and
        every input with its status. ``run()`` passes
        ``self._last_skipped_factors`` so the run carries the diagnostic; the
        read-only scope callers pass nothing and stay side-effect free.
        """
        live_o = _live_only("o.status", include_draft)
        live_c = _live_only("c.status", include_draft)
        live_a = _live_only("a.status", include_draft)
        live_b = _live_only("b.status", include_draft)
        factors: list[tuple[str, str, list[str], float, str | None, str]] = []
        if not affected_claims:
            return factors

        from .weights import (  # noqa: I001
            compute_operator_weights_batch,
            compute_operator_weight_from_props,
            OPERATOR_BASE_WEIGHT,
        )
        overlay = getattr(self, "_scenario_overlay", None)
        if not isinstance(overlay, dict):
            overlay = None
        ov_nodes = (overlay.get("nodes") or {}) if overlay else {}
        ov_labels = (overlay.get("labels") or {}) if overlay else {}
        ov_ops = (overlay.get("operators") or {}) if overlay else {}
        ov_direct = (overlay.get("direct_edges") or []) if overlay else []
        resident_op_ids: set[str] = set()

        # Batch 1: all operators connected to any affected claim. An operator
        # is a Point with is_operator=true OR an op_type (legacy nodes — the
        # projection layer treats bool(is_operator or op_type) as operator,
        # projection/__init__.py). Plain-point sources of IMPL/NAND edges are
        # operator-less direct edges (#888 W5) handled by Batch 3 below.
        # (Pre-#910 graphs are unaffected: plain points had no outgoing
        # IMPL/NAND edges, so the exclusion is behavior-neutral there.)
        # Draft operators are excluded (#780).
        op_info: dict[str, tuple[str, str | None, str | None]] = {}
        where_b1 = " AND ".join(
            ["(o.is_operator = true OR o.op_type IS NOT NULL)"]
            + ([live_o] if live_o else []) + ([live_c] if live_c else [])
        )
        rows: list = []
        # #7853: c is the affected claim (id-filtered) — id-anchored sweep.
        # #6211: the anchor needs the barrier, or the plan scans o:Point and
        # filters every edge (see _EP_ANCHOR_BARRIER).
        # #16586: when caller already resolved which epistemic labels exist in
        # FalkorDB for affected_claims, skip labels with 0 matching nodes.
        _sweep_labels = (
            tuple(present_labels)
            if present_labels is not None
            else EPISTEMIC_LABELS
        )
        _affected_list = list(affected_claims)
        for _label in _sweep_labels:
            _q = (
                f"MATCH (c:{_label}) WHERE c.id IN $ids "
                # Literal, not the constant: the rail cannot resolve a
                # module-level Name (#6976).
                "WITH * "
                "MATCH (o:Point)-[r:IMPL|NAND]->(c) "
                f"WHERE {where_b1} "
                "RETURN DISTINCT o.id, o.op_type, o.label, o.direction"
            )
            rows.extend(self._hop_query(
                _q, {"ids": _affected_list}, hop=None,
                phase="factor_extraction", frontier_size=len(_affected_list),
            ))
        for op_id, op_type, label, direction in rows:
            resident_op_ids.add(op_id)
            if _is_definitional_measurement_predicate(label):
                continue
            if op_id not in op_info:
                op_info[op_id] = (op_type, label, direction)
        if overlay:
            for _op_id, _entry in ov_ops.items():
                if not isinstance(_entry, dict) or _op_id in resident_op_ids:
                    continue
                _oedges = _entry.get("edges") or []
                if not any(_e.get("tgt") in affected_claims for _e in _oedges):
                    continue
                _op_props = _entry.get("props") or {}
                if _is_definitional_measurement_predicate(
                        _op_props.get("label")):
                    continue
                if ending_axes(
                        _op_props.get("status"),
                        bool(_op_props.get("outdated")),
                        is_closed=_op_props.get("isClosed"),
                        stage_slot=_op_props.get("pipelineSlot")):
                    continue
                if not include_draft and _op_props.get("status") == "draft":
                    continue
                if _op_id not in op_info:
                    op_info[_op_id] = (
                        _op_props.get("op_type"),
                        _op_props.get("label"),
                        _op_props.get("direction"),
                    )

        # Batch 3: operator-less direct edges (#888 W5, ONTOLOGY v3.5 §8
        # reification rule). A direct IMPL/NAND edge between two plain Points
        # (no is_operator, no op_type) is itself a binary factor: the source
        # endpoint plays the factor's role, messages live ON the edge
        # (forward: r.msg_alpha/r.msg_beta; back: r.back_msg_*), and
        # _update_factor computes the forward message from the source's belief
        # (its cavity, with no self-edge message) exactly as for an
        # operator-mediated factor. DIRECTION is read from the EDGE
        # (r.direction), defaulting to bidirectional when absent — the
        # operator node's direction applies only when an operator exists
        # (Batch 1 above). Weight parity with operator-mediated factors: an
        # explicit r.weight wins; otherwise the operator base weight applies
        # (NAND_BASE_WEIGHT — #855 — for NAND, 1.0 for IMPL). Parallel direct
        # edges between the same pair share one message slot (last-writer
        # wins) — unsupported; creation paths must not duplicate edges.
        # #6211: `(a.id IN $ids OR b.id IN $ids)` cannot be an index anchor —
        # the plan scans EVERY IMPL|NAND edge in the graph and filters. An edge
        # qualifies iff it touches the affected set at EITHER end, so two
        # sweeps — one anchored on each end — return exactly the OR's rows.
        # The unsplit form is measured at 0.36 s on a 23k-node / 160k-edge
        # graph REGARDLESS of the affected-set size; each anchored sweep is
        # bounded by the affected claims' incident edges.
        # Each edge is admitted EXACTLY ONCE, keyed on the EDGE (`id(r)`): the
        # target-anchored sweep takes every edge whose target is affected, and
        # the source-anchored sweep takes the remainder (`NOT b.id IN $ids`).
        # Two reasons the key is the edge and not the projected row:
        #   * a multi-labelled endpoint (``:Point:Object`` — a shape the write
        #     path can mint) is matched by TWO label sweeps, so its edges come
        #     back once per label; the pre-change single-query OR returned them
        #     once, and this list is appended to (unlike every other
        #     label-swept site, which dedupes on a node id);
        #   * two byte-identical PARALLEL direct edges are two factors, and a
        #     row-keyed dedupe would collapse them into one.
        # `id(r)` is unique per edge within the query and stable across the
        # sweeps, so it separates both cases exactly.
        # The NULL guard keeps an edge to a node without an `id` property:
        # `NOT (NULL IN …)` is NULL, which would silently drop the row the OR
        # form returned.
        _non_op = ("({x}.is_operator IS NULL OR {x}.is_operator = false) "
                   "AND {x}.op_type IS NULL")
        dir_rows: list = []
        _seen_dir: set = set()
        for _anchor in ("a", "b"):
            _other = "b" if _anchor == "a" else "a"
            _conds = [
                epistemic_disjunction(_anchor),
                epistemic_disjunction(_other),
                # #3139/#3154: index-independent non-operator form — a bare
                # `= false` drops every direct-edge factor on a GRAPH.COPY'd
                # graph (Batch 3 silently returns ∅).
                _non_op.format(x=_anchor),
                _non_op.format(x=_other),
            ]
            _conds.extend([live_a, live_b])
            if _anchor == "a":
                # The other sweep owns every edge touching the set from its
                # TARGET; this one owns the rest.
                _conds.append("(_other.id IS NULL OR NOT _other.id IN $ids)"
                              .replace("_other", _other))
            # #7902: both endpoints of a direct edge may carry any of the four
            # epistemic labels (the write path was widened with the same
            # helper). Traversal positions — the label disjunction goes in the
            # WHERE clause (FalkorDB rejects pattern-position disjunction).
            _cond_str = " AND ".join(_conds)
            for _label in _sweep_labels:
                _q = (
                    f"MATCH ({_anchor}:{_label}) WHERE {_anchor}.id IN $ids "
                    + _EP_ANCHOR_BARRIER +
                    "MATCH (a)-[r:IMPL|NAND]->(b) "
                    f"WHERE {_cond_str} "
                    "RETURN id(r), a.id, b.id, type(r), "
                    "       coalesce(r.direction, 'bidirectional'), r.weight, "
                    # #2351 (epic #2349 E-derived): the endpoints' claim classes
                    # AND their labels ride the SAME statement, so the override
                    # guard below adds no query (mirrors the #7902 label fan-out:
                    # every hop query carries the columns its consumers need).
                    # ⛔ The LABEL is not optional: ``claimClass`` is a :Point-only
                    # property, so ``coalesce(a.claimClass, 'asserted')`` on a
                    # :Subject/:Object/:Event endpoint yields 'asserted' for a node
                    # that is not a CLAIM at all — the exact conflation the write
                    # doors exclude (#2351 review). The guard fires only when BOTH
                    # endpoints are claims, which is what the door does.
                    "       a.status, b.status, "
                    "       coalesce(a.claimClass, 'asserted'), "
                    "       coalesce(b.claimClass, 'asserted'), "
                    "       labels(a), labels(b), r.label"
                )
                for _row in self._hop_query(
                    _q, {"ids": _affected_list}, hop=None,
                    phase="factor_extraction",
                    frontier_size=len(_affected_list),
                ):
                    if _row[0] in _seen_dir:
                        continue
                    _seen_dir.add(_row[0])
                    _pred = _row[12]
                    if _is_definitional_measurement_predicate(_pred):
                        continue
                    dir_rows.append(tuple(_row[1:12]))
        if overlay and ov_direct:
            # Resident direct edges carry no explicit idx in FalkorDB (the
            # bare MERGE writes none), so their key normalizes to 0 while an
            # overlay row keeps its own `idx` — parallel edges stay distinct
            # exactly as the resident arm's `id(r)` key keeps them (#16404 F1).
            _resident_direct_keys = {(e[0], e[1], e[2], 0) for e in dir_rows}
            for _edge in ov_direct:
                if not isinstance(_edge, dict):
                    continue
                _src = _edge.get("src")
                _tgt = _edge.get("tgt")
                _rel = _edge.get("rel")
                if _rel not in ("IMPL", "NAND"):
                    continue
                _edge_pred = _edge.get("label")
                if _is_definitional_measurement_predicate(_edge_pred):
                    continue
                if _src not in affected_claims and _tgt not in affected_claims:
                    continue
                _idx = _edge.get("idx")
                if not isinstance(_idx, int) or isinstance(_idx, bool):
                    _idx = 0
                _seen_key = (_src, _tgt, _rel, _idx)
                if _seen_key in _resident_direct_keys:
                    continue
                _sp = ov_nodes.get(_src) or {}
                _tp = ov_nodes.get(_tgt) or {}
                # #2422 parity: the resident Batch-3 query gates BOTH endpoints
                # on `live_a`/`live_b` (terminal word/flag/position/draft), so a
                # terminal endpoint drops the factor there. Mirror the operator
                # overlay arm's gate here — otherwise the hydrated ranking
                # admits a factor its resident twin drops.
                if any(
                    ending_axes(
                        _props.get("status"),
                        bool(_props.get("outdated")),
                        is_closed=_props.get("isClosed"),
                        stage_slot=_props.get("pipelineSlot"),
                    ) or (not include_draft
                          and _props.get("status") == "draft")
                    for _props in (_sp, _tp)
                ):
                    continue
                _s_iso = _sp.get("is_operator")
                _t_iso = _tp.get("is_operator")
                if not ((_s_iso is None or _s_iso is False)
                        and _sp.get("op_type") is None):
                    continue
                if not ((_t_iso is None or _t_iso is False)
                        and _tp.get("op_type") is None):
                    continue
                _slbl = ov_labels.get(_src) or "Point"
                _tlbl = ov_labels.get(_tgt) or "Point"
                if _slbl not in ("Point", "Subject", "Object", "Event"):
                    continue
                if _tlbl not in ("Point", "Subject", "Object", "Event"):
                    continue
                _resident_direct_keys.add(_seen_key)
                dir_rows.append((
                    _src, _tgt, _rel,
                    _edge.get("direction") or "bidirectional",
                    _edge.get("weight"),
                    _sp.get("status"), _tp.get("status"),
                    _sp.get("claimClass") or "asserted",
                    _tp.get("claimClass") or "asserted",
                    [_slbl], [_tlbl],
                ))
        for (src_id, tgt_id, rel, direction, weight,
             src_status, tgt_status, src_cls, tgt_cls,
             src_labels, tgt_labels) in dir_rows:
            if weight is None:
                weight = OPERATOR_BASE_WEIGHT
            # #2351: the ASSERTED-vs-DERIVED override guard, at the LOAD side.
            # This is the BACKSTOP, not the gate: the write path refuses to
            # create such a factor at all, so this arm exists for edges that
            # PREDATE the guard or were bulk-written. It blocks the leg that
            # would push the computed claim's belief into the authored one and
            # keeps the reverse leg, so a derived claim is still corroborated
            # by the authored belief it sits beside. Both legs blocked ⇒ the
            # factor is DROPPED and REPORTED (#6105/#689 discipline: a dead arm
            # contributes nothing, and the run says so rather than reporting
            # `converged` over a discarding it did silently).
            # ⛔ A non-``:Point`` endpoint is NOT a claim: it carries no
            # ``claimClass``, so its absent marker must not be read as the
            # ASSERTED default. ``claim_class.factor_direction_over_claims``
            # skips the guard unless BOTH sides are claims — the same rule the
            # write doors apply by building their target class set from
            # ``:Point`` rows only (#2351 review: reading a non-claim as
            # asserted silently narrowed — or dropped — a wiring the doors
            # deliberately keep writable).
            effective = claim_class.factor_direction_over_claims(
                direction,
                {src_cls} if "Point" in (src_labels or ()) else None,
                {tgt_cls} if "Point" in (tgt_labels or ()) else None,
            )
            if effective is None:
                logger.warning(
                    "Direct edge %s -[%s]-> %s: DERIVED source over ASSERTED "
                    "target — factor skipped (#2351)",
                    src_id, rel, tgt_id,
                )
                if skipped is not None:
                    skipped.append({
                        "operator_id": src_id,
                        "op_type": rel,
                        "reason": "derived_over_asserted",
                        # Both endpoints ARE the factor's inputs, so the count
                        # is 2 — never 0. ``participating_inputs`` is what
                        # consumers filter and summarise the #6105 report on,
                        # and a record that claims zero participants while its
                        # own ``inputs`` array names two contradicts itself.
                        "participating_inputs": 2,
                        "inputs": [
                            {"id": src_id, "status": src_status or "live"},
                            {"id": tgt_id, "status": tgt_status or "live"},
                        ],
                    })
                continue
            factors.append((src_id, rel, [src_id, tgt_id], float(weight),
                            None, effective))

        if not op_info:
            return factors

        # Batch 2: all inputs for all discovered operators, ordered by idx.
        # ORDER BY r.idx ensures source (idx=0) comes first — required
        # for directional IMPL: id_a = source, id_b = target so that
        # back-messages are correctly skipped. Draft inputs are stripped
        # IN PYTHON (#780): a draft claim contributes NO belief to a live
        # factor, but the unfiltered list is needed to (a) detect when the
        # idx-0 SOURCE was a draft — renumbering a live target into the
        # source slot would invert directional semantics — and (b)
        # distinguish draft-caused degradation from genuinely unary
        # operators (pre-existing behavior: _update_factor no-ops <2 inputs).
        # #9269: OPERATOR-SHAPED inputs are stripped the SAME way, in Python and
        # for the same two reasons — `c.is_operator` is projected instead of
        # being filtered in the WHERE clause. A Cypher-side filter drops the row
        # BEFORE this loop, so an operator-shaped idx-0 SOURCE of a directional
        # operator would vanish from `full_inputs`, `stripped` would stay 0, the
        # `source_stripped` guard below could not fire, and the first surviving
        # TARGET would be renumbered into the source slot (measured: an
        # `IMPL(direction='->')` wired `[shaped, B, C]` became `[B, C]`, i.e.
        # the message flowed B→C instead of shaped→{B, C}). It would also make
        # a 2-input operator collapse to a silent unary factor with no
        # `_last_skipped_factors` record (#6105's diagnostic is the only thing
        # that tells a caller the operator contributed nothing).
        op_inputs: dict[str, list[str]] = {op_id: [] for op_id in op_info}
        op_input_live: dict[str, list[bool]] = {op_id: [] for op_id in op_info}
        # Raw input ENDINGS for diagnostic surfacing (#992): when an operator
        # goes degenerate we name what ended every input (the legacy
        # outdated=true flag — #2422 review: a flag-dead input shows status
        # 'live' but is EP-dead, so the display must distinguish flag-dead —
        # and, since #13450, the POSITION axis: a closed input also reads
        # status 'live') so the silent-confidence-zero is traceable to the
        # offending inputs.
        op_input_status: dict[str, list[str | None]] = {op_id: [] for op_id in op_info}
        # idx_known flags operators whose EVERY input edge carries an idx —
        # create_operator always writes idx (source=0 first). Legacy/migrated
        # operators may have idx-less edges (all coalesce to 0): position 0
        # is then NOT provably the source, so the directional source-slot
        # guard must not fire (it could check the wrong slot — #943 review).
        op_idx_known: dict[str, bool] = {op_id: True for op_id in op_info}
        # #2351 (epic #2349 E-derived): each input's claim class, read from the
        # SAME Batch-2 statement (no extra query) and positionally aligned with
        # ``op_inputs`` so the override guard below can name the factor's SOURCE
        # slot (idx 0 — the position ``_update_factor`` reads the forward
        # message's belief from).
        # ``None`` marks an input that is NOT a claim (no ``:Point`` label, hence
        # no ``claimClass``) — distinct from a claim whose marker is absent.
        op_input_class: dict[str, list[str | None]] = {op_id: [] for op_id in op_info}
        rows = self._hop_query(
            "MATCH (o:Point)-[r:IMPL|NAND]->(c) "
            "WHERE o.id IN $ids "
            f"AND {epistemic_disjunction('c')} "
            # #9269: `c.is_operator` is PROJECTED, not filtered — the row must
            # reach the loop below so a stripped idx-0 source can be detected
            # (see the note above the input dicts). #2351 projects its own two
            # columns on the SAME statement: the loop body below reads all
            # three, so the clause carries all three.
            # #13450: the ending rule's POSITION axis is projected too
            # (``isClosed`` / ``pipelineSlot``). The participation test below
            # used to read only the two WORD columns this statement fetched, so
            # a node ended by ``isClosed`` or a terminal stage still voted. Both
            # columns come on the SAME statement — the strip needs no extra
            # round trip, and the diagnostic can name the axis.
            "RETURN o.id, c.id, r.idx, c.status, coalesce(c.outdated, false), "
            "       coalesce(c.isClosed, false), c.pipelineSlot, "
            "       coalesce(c.claimClass, 'asserted'), labels(c), c.is_operator "
            "ORDER BY coalesce(r.idx, 0), c.id",
            {"ids": list(op_info.keys())}, hop=None,
            phase="factor_extraction", frontier_size=len(op_info),
        )
        _merged_ops: set[str] = set()
        if overlay:
            _seen_op_inputs = {(r[0], r[1]) for r in rows}
            _falkor_ops = {r[0] for r in rows}
            for _op_id in op_info:
                _entry = ov_ops.get(_op_id)
                if not isinstance(_entry, dict):
                    continue
                _oedges = sorted(
                    _entry.get("edges") or [],
                    key=lambda e: (
                        e.get("idx")
                        if isinstance(e.get("idx"), int) and not isinstance(e.get("idx"), bool)
                        else 0,
                        str(e.get("tgt")),
                    ),
                )
                _added_any = False
                for _e in _oedges:
                    _cid = _e.get("tgt")
                    if not isinstance(_cid, str) or not _cid:
                        continue
                    if (_op_id, _cid) in _seen_op_inputs:
                        continue
                    _seen_op_inputs.add((_op_id, _cid))
                    _props = ov_nodes.get(_cid) or {}
                    _lbl = ov_labels.get(_cid) or "Point"
                    rows.append((
                        _op_id, _cid, _e.get("idx"),
                        _props.get("status"),
                        bool(_props.get("outdated")),
                        bool(_props.get("isClosed")),
                        _props.get("pipelineSlot"),
                        _props.get("claimClass") or "asserted",
                        [_lbl], _props.get("is_operator"),
                    ))
                    _added_any = True
                if _added_any and _op_id in _falkor_ops:
                    _merged_ops.add(_op_id)
            if _merged_ops:
                # #17480: partially-resident operators merge evicted endpoints
                # from the truth-store overlay; re-sort merged operators by
                # (coalesce(idx, 0), claim_id) so an overlay-hydrated idx=0
                # source is never appended after a resident idx=1 target.
                _by_op: dict[str, list] = {}
                _other_rows: list = []
                for _row in rows:
                    if _row[0] in _merged_ops:
                        _by_op.setdefault(_row[0], []).append(_row)
                    else:
                        _other_rows.append(_row)
                for _op_id in sorted(_by_op):
                    _by_op[_op_id].sort(
                        key=lambda r: (
                            r[2]
                            if isinstance(r[2], int) and not isinstance(r[2], bool)
                            else 0,
                            str(r[1]),
                        ),
                    )
                    _other_rows.extend(_by_op[_op_id])
                rows = _other_rows
        for (op_id, claim_id, idx, status, outdated, is_closed, stage_slot,
             input_cls, input_labels, is_operator) in rows:
            op_inputs[op_id].append(claim_id)
            # ``claimClass`` lives only on :Point (#7902 lets an operator input
            # be a :Subject/:Object/:Event): a non-claim input contributes NO
            # class, so ``None`` — never the asserted default (#2351 review).
            op_input_class[op_id].append(
                input_cls if "Point" in (input_labels or ()) else None)
            # Participation is UNCONDITIONAL on the ending (#2422): an ended
            # input is DEAD for EP and NEVER participates — include_draft=True
            # re-includes DRAFTS only (the #780 escape hatch), never an ended
            # node. A None status = legacy live node.
            #
            # #13450: "ended" is answered by the SHARED predicate over BOTH
            # axes, not by the two columns this arm used to read. Since #13034
            # the rule has two SOURCES (design §6): the lifecycle WORD
            # (``status`` in the terminal vocabulary, or the legacy
            # ``outdated=true`` flag ``invalidate_point`` writes without
            # touching status) and the POSITION axis (the durable ``isClosed``
            # marker, or a stage in the ``terminal`` pipeline slot). Either one
            # alone is an ending. Reading only the word was the defect: a
            # closed Point/Object and a terminal-slot node kept voting with
            # whatever posterior they held (measured 1.63906 / 1.03267 and
            # 1.77685 / 0.95610 against a live control of 1.63906 / 1.03267).
            # ⛔ The vocabulary is the POINT family's, as it always was here
            # (``is_terminal_status``'s default) — the family seam is a
            # separate question (#3301) and this arm is not the place to open
            # it. ``ending_axes`` is the ONE declaration of the rule: the
            # boolean and the axis names the diagnostic prints are the same
            # answer, so they cannot disagree.
            # #9269: an OPERATOR-SHAPED input never participates, under BOTH
            # modes (it is not a claim, so no escape hatch applies). The value
            # test is IDENTITY against None/False, not truthiness: it must match
            # the Cypher predicate `(is_operator IS NULL OR is_operator = false)`
            # exactly, and `0 == False` in Python would wrongly admit a numeric
            # spelling the engine excludes (`0 = false` is false in Cypher).
            is_operator_shaped = not (is_operator is None or is_operator is False)
            ending = ending_axes(status, outdated, is_closed=is_closed,
                                 stage_slot=stage_slot)
            is_terminal = bool(ending)
            participates = (not is_terminal
                            and (status != "draft" or include_draft)
                            and not is_operator_shaped)
            op_input_live[op_id].append(participates)
            # Display: the status word plus EVERY axis that ended it, so the
            # #992 diagnostic names the ending rather than leaving a dead input
            # looking live (a flag-dead input was already "live(outdated)";
            # #13450 adds the position axis, which printed a closed node as
            # plain "live"). An operator-shaped input is named by its SHAPE —
            # it is not dead by currency, so a status label would misdirect
            # whoever reads the skipped-factor record.
            if is_operator_shaped:
                op_input_status[op_id].append("operator-shaped")
            else:
                op_input_status[op_id].append(
                    _input_status_label(status, ending))
            if idx is None:
                op_idx_known[op_id] = False

        # Assemble factors. Resident operators are priced in ONE batched
        # 3-query pass (#16472) instead of a per-operator N+1; overlay-only
        # operators and partially-resident operators whose overlay carries
        # missing endpoints or truth-store mitigations (#17480) use the
        # record-hydrated pure-props path below.
        _overlay_weight_ops: set[str] = set()
        if overlay:
            for op_id in op_info:
                _entry = ov_ops.get(op_id)
                if not isinstance(_entry, dict):
                    continue
                if (
                    op_id not in resident_op_ids
                    or op_id in _merged_ops
                    or bool(_entry.get("mitigations"))
                ):
                    _overlay_weight_ops.add(op_id)
        resident_weight_ops = [
            op_id for op_id in op_info if op_id not in _overlay_weight_ops
        ]
        resident_weights = (
            compute_operator_weights_batch(self.proj, resident_weight_ops)
            if resident_weight_ops else {}
        )
        for op_id, (op_type, label, direction) in op_info.items():
            # Defensive: pre-migration operators without direction default to bidirectional
            if direction is None:
                direction = "bidirectional"
                logger.warning(
                    "Operator %s has no direction property — defaulting to 'bidirectional'. "
                    "Run graph-scripts/migrate_direction.py to backfill.",
                    op_id,
                )
            full_inputs = op_inputs.get(op_id, [])
            # Always filter to participating inputs. Drafts are stripped only
            # under the default (include_draft=False, #780); terminal inputs
            # are stripped under BOTH modes (#2422 — a terminal claim's ghost
            # must not vote even on the include_draft escape-hatch path).
            input_ids = [
                cid for cid, live in zip(full_inputs, op_input_live[op_id])  # noqa: B905
                if live
            ]
            stripped = len(full_inputs) - len(input_ids)
            if stripped:
                skip_reason = None
                if (not all(direction_flows(direction))
                        and op_idx_known[op_id]
                        and full_inputs
                        and not op_input_live[op_id][0]):
                    # The idx-0 SOURCE was stripped (a draft under the
                    # default, or a terminal point under either mode) —
                    # keeping this factor would renumber a live target into
                    # the source slot and invert directional semantics
                    # (#780 review-fix; #2422 extends to terminal sources).
                    # #13450: the stripped source is NAMED by its ending — the
                    # axis is what a reader needs to know why the factor went
                    # (a closed source, a terminal-slot source, a dead word).
                    logger.warning(
                        "Operator %s: source stripped (%s) — factor skipped "
                        "(non-bidirectional with stripped source, "
                        "#780/#2422/#13450)",
                        op_id,
                        op_input_status[op_id][0]
                        if op_input_status[op_id] else "unknown",
                    )
                    skip_reason = "source_stripped"
                elif len(input_ids) < 2 <= len(full_inputs):
                    # Degradation below 2 participating inputs — the factor
                    # must change NO live posterior (#780); matches the SVBP-
                    # path convention. Name every input's ENDING so the
                    # silent zero-confidence is traceable (#992, and #13450 for
                    # the position axis).
                    logger.warning(
                        "Operator %s: %d/%d inputs stripped — factor skipped "
                        "(degenerate, #780/#2422/#13450). Inputs: [%s]",
                        op_id, stripped, len(full_inputs),
                        ", ".join(
                            f"{cid.split('-')[-1]}={s}"
                            for cid, s in zip(full_inputs, op_input_status[op_id])  # noqa: B905
                        ),
                    )
                    skip_reason = "degenerate"
                if skip_reason is not None:
                    # #6105: the run's dropped factors are reported, not just
                    # logged — see _last_skipped_factors.
                    if skipped is not None:
                        skipped.append({
                            "operator_id": op_id,
                            "op_type": op_type,
                            "reason": skip_reason,
                            "participating_inputs": len(input_ids),
                            "inputs": [
                                {"id": cid, "status": st}
                                for cid, st in zip(
                                    full_inputs, op_input_status[op_id], strict=True)
                            ],
                        })
                    continue
            # #2351 (epic #2349 E-derived): the ASSERTED-vs-DERIVED override
            # guard — the LOAD-side BACKSTOP to the write path's refusal. A
            # DERIVED claim must not push belief INTO an ASSERTED one: the leg
            # that would do so is blocked (the reverse leg survives, so a
            # derived claim is still corroborated by the authored belief beside
            # it). The factor's SOURCE slot is ``input_ids[0]`` — the position
            # ``_update_factor`` reads the forward message's belief from and
            # pushes into ``input_ids[1]`` — and the classes are read from the
            # SAME Batch-2 statement, so this costs no query. Both legs blocked
            # ⇒ the factor is DROPPED and
            # reported (#6105), never silently discarded while the run reports
            # `converged`.
            _input_classes = [
                cls for cls, live in zip(
                    op_input_class[op_id], op_input_live[op_id], strict=True)
                if live
            ]
            # The SOURCE slot is ``input_ids[0]`` — the FIRST SURVIVING input,
            # because that is the list ``_update_factor`` receives and the
            # position it reads the forward message's belief from (fwd writes
            # into ``input_ids[1]``, bwd into ``input_ids[0]``). It is NOT idx 0
            # of the FULL list: a stripped input is not in the factor at all,
            # so classifying it describes a claim EP never uses — and on a
            # BIDIRECTIONAL factor the #780/#2422 source-stripped guard does
            # not fire, so that misattribution blocked the corroboration leg
            # and let the derived->asserted leg flow (#2351 review, P0).
            # ``None`` (a non-claim input, #7902) is preserved into the source
            # slot so the helper can decline: a non-claim carries no class, and
            # an empty target collection is NOT "an asserted target" either —
            # ``any_asserted(∅)`` is True, which is right for ONE id carrying no
            # marker and wrong for a side that is not a claim at all. A
            # degenerate single-input factor therefore keeps its token, exactly
            # as before (#2351 review).
            _source_classes = (
                {_input_classes[0]}
                if _input_classes and _input_classes[0] is not None
                else None
            )
            _target_classes = {c for c in _input_classes[1:] if c is not None}
            # ⛔ NOT gated on ``op_idx_known`` (#10364). The sibling
            # source-slot guard above IS gated, and correctly so: its verdict
            # ("the idx-0 SOURCE was stripped") is only meaningful if idx 0 is
            # provably the source, so with idx-less edges it must stand down
            # (#943 review). This guard asks a different question — which leg
            # of THIS factor pushes a derived claim's belief into an asserted
            # one — and that question is POSITIONAL: ``_update_factor`` sends
            # ``fwd`` from ``input_ids[0]`` into the rest and ``bwd`` the other
            # way, and the class sets below are read at those same positions.
            # A mis-identified DECLARED source therefore cannot invert this
            # verdict: whichever slot the derived endpoint occupies, the leg
            # that would carry its belief INTO the asserted one is the leg
            # blocked. Standing down instead propagated an idx-less
            # ``derived -> asserted`` factor with its direction UNCHANGED while
            # the identical wiring carrying ``idx`` was dropped and reported —
            # the same wiring surviving or not depending only on whether the
            # edges carry ``idx`` (#10364, measured both ways).
            effective = claim_class.factor_direction_over_claims(
                direction,
                _source_classes,
                _target_classes,
            )
            if effective is None:
                logger.warning(
                    "Operator %s: DERIVED source over ASSERTED target — "
                    "factor skipped (#2351)",
                    op_id,
                )
                if skipped is not None:
                    skipped.append({
                        "operator_id": op_id,
                        "op_type": op_type,
                        "reason": "derived_over_asserted",
                        "participating_inputs": len(input_ids),
                        "inputs": [
                            {"id": cid, "status": st}
                            for cid, st in zip(
                                full_inputs, op_input_status[op_id], strict=True)
                        ],
                    })
                continue
            direction = effective
            if op_id in _overlay_weight_ops:
                _entry = ov_ops.get(op_id) or {}
                _op_props = dict(_entry.get("props") or {})
                if not _op_props.get("op_type") and op_type:
                    _op_props["op_type"] = op_type
                _oedges = _entry.get("edges") or []
                _input_ops = sum(
                    1 for _e in _oedges
                    if (ov_nodes.get(_e.get("tgt")) or {}).get(
                        "is_operator") is True)
                weight = compute_operator_weight_from_props(
                    _op_props,
                    input_ops_count=_input_ops,
                    mitigation_rows=_entry.get("mitigations") or (),
                )
            else:
                weight = resident_weights.get(op_id, 1.0)
            factors.append((op_id, op_type, input_ids, weight, label, direction))
        return factors

    # ── Calibration ──────────────────────────────────────────────

    @staticmethod
    def confidence_to_prior(confidence: float, k: float = 2.0,
                            uniform_threshold: float = 0.05) -> tuple[float, float]:
        """Convert extractor confidence (0-1) to Beta(α, β) prior.

        Extractor confidence 0.8 → Beta(1+0.8k, 1+0.2k).
        Confidence near 0.5 → Beta(1,1) uniform (no information).

        Malformed confidence (None, bool, non-numeric, NaN/±inf) falls back
        to the uniform Beta(1,1) — never a NaN/degenerate prior that would
        silently zero downstream weights (#326). Out-of-range values are
        clamped to [0,1] before conversion.

        Args:
            confidence: extractor confidence in [0, 1]
            k: evidence strength multiplier (default 2 = mild prior)
            uniform_threshold: |c-0.5| < threshold → uniform prior
        """
        if confidence is None or isinstance(confidence, bool):
            return (1.0, 1.0)
        try:
            conf = float(confidence)
        except (TypeError, ValueError):
            return (1.0, 1.0)
        if not math.isfinite(conf):
            return (1.0, 1.0)
        conf = max(0.0, min(1.0, conf))
        if abs(conf - 0.5) < uniform_threshold:
            return (1.0, 1.0)
        return (1.0 + conf * k, 1.0 + (1.0 - conf) * k)

    # ── Public API ────────────────────────────────────────────────

    def compute_confidence(
        self,
        claim_id: str,
        *,
        visible_ids: set[str] | frozenset[str] | None = None,
        _boundary_inspection: object = _BOUNDARY_INSPECTION_UNSET,
    ) -> dict:
        # #16801 / SEARCH-ARCHITECTURE §7: on a partial-residency declaration,
        # refuse a claim within 2 hops of the truncation boundary; annotate a
        # distant boundary as degraded. Complete graph (or the marker
        # disarmed) => inspection is None, so every key below is byte-identical
        # to the pre-#16801 answer.
        #
        # ``_boundary_inspection`` lets a caller that ALREADY inspected this
        # claim (the SDK door, one per dream pass) hand its result in, so the
        # same claim is not walked — and its declaration query not re-issued —
        # twice (#16808 review, P2).
        inspection = (
            inspect_ep_truncation_boundary(self.g, claim_id)
            if _boundary_inspection is _BOUNDARY_INSPECTION_UNSET
            else _boundary_inspection
        )
        if (inspection is not None
                and inspection.degradation == DEGRADED_INSUFFICIENT_GRAPH):
            return ep_boundary_refusal(claim_id, inspection)
        boundary_degraded = (
            inspection.degradation
            if inspection is not None
            and inspection.degradation == DEGRADED_TRUNCATED_BOUNDARY
            else None
        )
        a, b = self._read_node(claim_id)
        total = a + b
        if total <= 0:
            # #330: degenerate stored params (0,0) — uniform Beta(1,1) fallback
            # instead of ZeroDivisionError.
            result = {"mean": 0.5, "variance": 1/12,
                      "alpha": a, "beta": b, "effective_n": 0}
        else:
            result = {
                "mean": a / total,
                "variance": (a * b) / (total * total * (total + 1)),
                "alpha": a, "beta": b, "effective_n": total,
            }
        vis = resolve_visible_ids(visible_ids)
        if vis is not None and (
            not is_id_visible(claim_id, vis)
            or claim_id in claims_with_hidden_incident_edges(
                self.g, [claim_id], vis,
            )
        ):
            # #16596: retain the single shared confidence mean while omitting
            # raw alpha, beta, variance, and effective_n to close the
            # closed-form alpha+beta = mean*(1-mean)/variance - 1 leak.
            # A target outside the visibility set is hidden by definition (F2).
            hidden = {"mean": result["mean"]}
            if boundary_degraded is not None:
                hidden["degraded"] = boundary_degraded
            return hidden
        if boundary_degraded is not None:
            result["degraded"] = boundary_degraded
        return result

    def get_contested_claims(
        self,
        variance_threshold: float = 0.04,
        *,
        visible_ids: set[str] | frozenset[str] | None = None,
    ) -> list[dict]:
        # #2490: terminal claims (status in the terminal vocab OR the legacy
        # outdated flag) are EXCLUDED — their posterior decays to vacuity at
        # the terminalizing write, so include-terminal surfaces must not list
        # them as contested.
        #
        # #3415: PRIOR-ONLY baselines are excluded too. A #2199 declared
        # baseline (``baseline_set=true``, no ``posterior_alpha``) is the
        # canonical 'baseline' state of ``ep_measurement_state`` — its
        # variance is the WIDTH OF THE DECLARED PRIOR, not a measured
        # contention, and it reads ``contested=False`` on every other
        # canonical surface (annotate_ep_batch / why / rankers /
        # ``sdk._review_prune`` — of which annotate_ep_batch and why are
        # themselves ``:Point``-anchored, so for an ENTITY the agreement below
        # is untestable; see the per-label gate note further down). Applying
        # the 0.04 posterior bar to a prior
        # width listed the same node as contested here while those four read
        # it unmeasured — the residual #2206/#3276-class disagreement THIS
        # gate closes (an explicitly declared prior wider than the bar, e.g.
        # ``set_point_baseline(2, 1)`` Beta(2,1) v=0.0556, used to surface;
        # the system default Beta(3,1) v=0.0375 stays under the bar either
        # way — and since #6151 an authored word is one weak body on top of
        # that default, so ``credibility='low'`` is now Beta(3.1,1)
        # v=0.03616, also under the bar).
        #
        # Deliberately STILL NO measured gate: a genuinely UNMEASURED live
        # claim (no persisted prior at all -> coalesce to Beta(1,1), v=1/12)
        # MUST list (test_agent_ops_supersede:169 pin — the post-supersede
        # unmeasured successor surfaces until a successful dream resolves
        # it). Only the declared-baseline state is removed; ``unmeasured``
        # keeps its deliberate listing. See ``sdk._review_prune`` for the
        # sibling scan that ALSO requires measurement.
        from .search_engine import (
            CONTESTED_CONFLICT_THRESHOLD,
            beta_variance_cypher,  # #11702: the ONE width formula
            ep_measured_cypher,
            ep_prior_only_cypher,
            ep_variance_admissible_cypher,  # #11702: the variance-SCAN rule
        )
        # #7927: ``n`` is the SUBJECT of this scan — contested claims are
        # enumerated GRAPH-WIDE (no id anchor to index), so the labels come
        # from the shared ``live.EPISTEMIC_LABELS`` declaration and one
        # label-anchored scan runs per label (each label keeps its own scan
        # instead of degenerating into a bare all-node walk). Never a
        # hand-spelled label literal.
        #
        # ``is_operator`` must admit UNSET as well as false — a
        # :Subject/:Object/:Event carries no ``is_operator`` at all, so a bare
        # ``= false`` drops every non-Point belief by NULL rather than by the
        # predicate it states.
        #
        # PER-LABEL PERSISTED-POSTERIOR GATE. An earlier version of this note
        # OVERCLAIMED it — re-measure before trusting any sentence here.
        # The "unmeasured live claim MUST list" rule (the :169 pin) is the CLAIM
        # rule and stays exactly as it was for ``:Point``. Entity labels differ
        # in ONE respect: ``create_entity`` rejects belief props, so a
        # STRUCTURALLY-ONLY entity has no persisted prior at all and its
        # Beta(1,1) fallback sits at the MAXIMUM possible variance
        # (1/12 = 0.0833) — every such node on the graph would list, forever, at
        # the top of a variance-descending report. So an entity lists only once
        # SOME posterior was persisted on it.
        #
        # WHAT THIS GATE IS, STATED BECAUSE AN EARLIER VERSION OF THIS COMMENT
        # OVERCLAIMED IT: it separates "wired into at least one factor" from
        # "structurally orphaned" — NOT "informative" from "uninformative".
        # The claim that "nothing would ever measure them" is FALSE since #7902
        # widened the EP factor extraction: a non-Point endpoint of a factor is
        # measured, which ``test_7902_write_path_label_widening::
        # test_operator_non_point_input_is_ep_live`` asserts by reading the
        # neighbour's posterior back — and ``_affected_claims`` resolves a
        # non-Point SEED too, so an entity reached only as a seed is measured as
        # well. A
        # measured-but-evidence-free entity reaches a SYMMETRIC posterior
        # (α=β, measured 1.26/1.26 → variance 0.071), which is over the 0.04 bar
        # and DOES list — consistent with every other surface, which reads such
        # a node as measured-with-a-wide-posterior rather than unmeasured.
        # Narrowing further would mean gating on posterior ASYMMETRY or on a
        # persisted measurement marker: a semantic change to this report's
        # contract that would silently reclassify ``:Point`` rows too, so it is
        # deliberately NOT taken inside a read-widening change.
        #
        # RECORDED ENTITY DIVERGENCES (so the "agreement" claimed above is not
        # read as covering them). A MEASURED :Subject/:Object/:Event belief
        # lists HERE and cannot list on: ``sdk._review_prune`` (``MATCH
        # (n:Point)``, noted in place) and ``search_engine.annotate_ep_batch``
        # (``:Point``-anchored for both the id anchor and the evidence reads,
        # additionally gated at its only search call site by ``entity_type ==
        # "point"``). Each is a separate read surface outside #7927's six; do NOT
        # "harmonize" one of them by analogy without deciding which surface the
        # entity belongs on. ⚠️ ``why.py`` WAS on this list and is NOT any more:
        # #11928 swept every why-layer anchor and traversal position over the
        # four labels (a goal ``:Object`` and a reading ``:Event`` are now
        # explainable), keeping the supersession read ``:Point``-only because
        # that gate is #11824's. Do not cite this paragraph as evidence that the
        # why layer is Point-bound.
        #
        # NON-OPERATOR predicate (review, P2 — two reviewers). ``is_operator``
        # ALONE now lies on the Point leg: the pre-#7927 form was a bare
        # ``= false``, so a legacy ``op_type``-only operator (#2205/#943 — a
        # Point carrying ``op_type`` and NO ``is_operator``) was excluded by
        # NULL. Admitting UNSET, as the entity labels need, silently re-admitted
        # exactly that class, and with NO measured gate on Point a legacy
        # operator coalesces to Beta(1,1) (v = 1/12) and sorts to the TOP of a
        # report about claims — an operator is not a claim. So this uses the
        # CANONICAL non-operator predicate (``sdk._operator_scope_clauses``,
        # #7108; ``_graph_claim_count`` in this file spells it the same way):
        # both halves are load-bearing, and the UNSET admission is only the
        # first.
        rows: list = []
        for _label in EPISTEMIC_LABELS:
            conds = [
                "(n.is_operator IS NULL OR n.is_operator = false)",
                "n.op_type IS NULL",
                _terminal_excluded("n.status"),
                f"NOT {ep_prior_only_cypher('n')}",
                # #11702 cycle 13: the WIDTH rule, not just "a pair exists".
                # The operands are coalesced to 1.0 below so a variance can be
                # computed at all, and that default FABRICATES a width for a
                # half pair — measured: an α-only claim (absent everywhere
                # else) listed here at `variance 0.0889, contested True`
                # while `annotate_ep_batch`, the rankers and `why` said
                # `absent / 0.0 / False`. A mirror-only claim is the mirror
                # case (no operands, so the defaults also answer the Beta(1,1)
                # MAXIMUM 1/12 and it sorts to the top of an "how uncertain
                # are we" report). The composite also refuses a negative
                # operand and the zero-total pair.
                ep_variance_admissible_cypher("n"),
            ]
            if _label != EPISTEMIC_LABELS[0]:
                # The canonical measurement predicate (#3276), not a re-spelling:
                # composed with the prior-only conjunct above it is exactly
                # ``ep_measured_cypher``, and spelling it out here is how this
                # function's OWN subject — the #3415/#2206/#3276 "contested
                # here, unmeasured there" disagreement — gets reintroduced by
                # the next edit to either term.
                conds.append(ep_measured_cypher("n"))
            rows.extend(_ro_query(self.g)(
                f"MATCH (n:{_label}) "
                "WHERE " + " AND ".join(conds) + " "
                # ⛔ #11702 cycle 27: the 1.0 defaults are why a claim with NO
                # operands at all can be listed at the Beta(1,1) MAXIMUM width
                # 1/12 — that listing is the #169 decision and is deliberate —
                # but the ROW than carries `alpha: 1.0, beta: 1.0` as if they
                # were STORED. They are not: they are the uniform prior the
                # claim is measured AGAINST, never `variance: 0.083333` beside
                # `annotate_ep_batch`'s `absent / mean None / variance 0.0` for
                # the same node. So read the returned `alpha`/`beta` as the
                # prior this scan compares to, never as a persisted pair — the
                # two surfaces agree about the claims that HAVE a width, and
                # this arm is the recorded exception (see the note below).
                "WITH n, coalesce(n.posterior_alpha, n.ep_alpha, 1.0) AS a, "
                "     coalesce(n.posterior_beta, n.ep_beta, 1.0) AS b "
                # #11702 cycle 11: `toFloat` on every operand. FalkorDB's
                # `/` is INTEGER division on integer operands, and α/β are
                # stored as ints when written as ints (`update_point(2, 2)`) —
                # so a genuinely contested integer-pair claim computed v = 0,
                # failed `v > $t`, and was omitted here while
                # `annotate_ep_batch`, `why` and all three rankers reported
                # variance 0.05 / contested True for the same claim.
                # #11702 cycle 15: the WIDTH comes from the shared twin — it
                # carries the `toFloat` guard cycle 11 added here (an int-stored
                # (2, 2) computed v = 0 and the claim was omitted) AND the
                # representability band, without which a large pair answers NaN
                # and `v > $t` silently drops it.
                f"WITH n, a, b, {beta_variance_cypher('a', 'b')} AS v "
                # Entity labels store their text in name/title — a Point's
                # ``content``-only read returned None for them.
                # ONTOLOGY v3.47 P16: when n.ep_conflict is stored by Tilted-Beta
                # EP, use it (>= 0.5) so debated high-prior claims surface and
                # measured neutral claims do not false-alarm; keep variance
                # fallback for unmeasured/legacy claims where ep_conflict IS NULL.
                "WHERE (n.ep_conflict IS NOT NULL AND toFloat(n.ep_conflict) >= $conflict_t) "
                "   OR (n.ep_conflict IS NULL AND v > $t) "
                # ``:Event`` writers stamp ``id`` (``entities._upsert_event``
                # sets it "for edge matching") but key on ``eventId``, so the
                # coalesce keeps the row ADDRESSABLE. The dedupe below keys on
                # ``id(n)``, not on this value — see its own note.
                f"RETURN {epistemic_identity('n')}, id(n), "
                "       a, b, v, "
                "       coalesce(n.content, n.name, n.title, n.label, '')",
                params={"t": variance_threshold,
                        "conflict_t": CONTESTED_CONFLICT_THRESHOLD},
            ).result_set)
        # A multi-labelled node (``:Point:Object`` — a dual label ``update_point``
        # PROBES, never mints: no production path adds ``:Object`` to a ``:Point``)
        # is returned by MORE THAN ONE sweep: collapse, first-wins,
        # so it is listed once (the Point leg runs first and is the label the
        # claim rule applies to).
        # The dedupe key is the INTERNAL node id (``row[1]``), which is unique.
        # The returned identity (``row[0]``) is not: ``id`` is a tested-colliding
        # property — ``_event_guarded_merge``'s suffix branch leaves ``id`` at
        # the candidate while ``eventId`` takes the suffix, so two distinct
        # Events coalesce to the SAME value and a value-keyed dedupe would drop
        # one of them from the report (measured: two rows collapsed to one).
        by_nid: dict[object, list] = {}
        for row in rows:
            by_nid.setdefault(row[1], row)
        # A per-label ``ORDER BY`` cannot order the MERGED set, and Cypher row
        # order across four queries never decides an order — sort here,
        # variance-descending with an identity tiebreak for determinism.
        ordered = sorted(by_nid.values(),
                         key=lambda r: (-float(r[4]), str(r[0]), str(r[1])))
        vis = resolve_visible_ids(visible_ids)
        if vis is None:
            return [{"id": r[0], "content": r[5], "alpha": r[2],
                     "beta": r[3], "variance": r[4]} for r in ordered]
        visible_rows = [r for r in ordered if is_id_visible(r[0], vis)]
        if not visible_rows:
            return []
        cand_ids = [r[0] for r in visible_rows]
        vis_nand_claims = claims_with_visible_nands(self.g, cand_ids, vis)
        surviving = [r for r in visible_rows if r[0] in vis_nand_claims]
        if not surviving:
            return []
        hidden_claims = claims_with_hidden_incident_edges(
            self.g, [r[0] for r in surviving], vis,
        )
        out: list[dict] = []
        for r in surviving:
            if r[0] in hidden_claims:
                out.append({"id": r[0], "content": r[5]})
            else:
                out.append({"id": r[0], "content": r[5], "alpha": r[2],
                            "beta": r[3], "variance": r[4]})
        return out

    # §17.1 LANE (#9206): APPLY-FIRST, DECLARED. The `REMOVE` of the edge
    # message slots runs FIRST and its record follows, because the record is
    # stated over the DELETE's own OUTCOME (`RETURN count(r)` / the committed
    # edge set) — #5380's design, one direction only: a record written before
    # the drop could name slots that were never dropped. `_emit_edge_message_
    # clear` describes the drop completely (its fold clears exactly the scope
    # this statement cleared), so this is not the #9068 shape: the write IS
    # journaled, after it lands.
    @_declares_apply_first_write_lane("ep.invalidate_messages")
    def invalidate_messages(self, point_ids: list[str] | None = None, *,
                            dressed_only: bool = False) -> int:
        """Drop graph-persisted EP message state (epic 903-C4, #1242).

        Warm-start seeds from the edge ``msg_alpha/beta`` (+ ``back_msg_*``)
        properties — when the factor graph changes those seeds are stale and
        must be dropped so the next warm-started run recomputes instead of
        reusing them.

        ``point_ids=None`` drops messages on ALL IMPL|NAND edges (cheap full
        drop — used on evidence/baseline changes, where every prior can
        affect any factor). A point list drops only the edges touching those
        points (topology changes — create/delete operator/edge).

        ``dressed_only=True`` restricts the match to edges that actually carry
        a message slot, so a composite write that clears brand-new bare edges
        pays no no-op journal record (nothing was removed, so a rebuild has
        nothing to resurrect). Default False keeps the #5380 matched-edge
        count unchanged.

        Returns the number of edges whose messages were dropped.
        """
        _dressed = (
            "(r.msg_alpha IS NOT NULL OR r.msg_beta IS NOT NULL "
            "OR r.back_msg_alpha IS NOT NULL OR r.back_msg_beta IS NOT NULL)"
        )
        if point_ids is None:
            _where = f"WHERE {_dressed} " if dressed_only else ""
            rows = self.g.query(
                "MATCH ()-[r:IMPL|NAND]->() "
                f"{_where}"
                "REMOVE r.msg_alpha, r.msg_beta, "
                "       r.back_msg_alpha, r.back_msg_beta "
                "RETURN count(r)"
            ).result_set
            count = int(rows[0][0]) if rows else 0
            # #5380: the drop is committed state — journal it, or a rebuild
            # resurrects the seeds the live graph just dropped.
            if count:
                self._emit_edge_message_clear("all")
            return count
        if not point_ids:
            return 0
        _extra = f"AND {_dressed} " if dressed_only else ""
        rows = self.g.query(
            "MATCH (p)-[r:IMPL|NAND]-() "
            f"WHERE {epistemic_disjunction('p')} AND p.id IN $ids "
            f"{_extra}"
            "REMOVE r.msg_alpha, r.msg_beta, "
            "       r.back_msg_alpha, r.back_msg_beta "
            "RETURN count(DISTINCT r)",
            params={"ids": list(point_ids)},
        ).result_set
        count = int(rows[0][0]) if rows else 0
        if count:
            self._emit_edge_message_clear("touching", point_ids)
        return count

    # §17.1 LANE (#9206): APPLY-FIRST, DECLARED — same shape and same reason as
    # `invalidate_messages` above (record stated over the committed set).
    @_declares_apply_first_write_lane("ep.invalidate_factor_messages")
    def invalidate_factor_messages(self, point_ids: list[str]) -> int:
        """Drop messages on ALL edges of every operator connected to a point.

        #2422: terminalization (retract / invalidate / supersede) must kill the
        dead claim's GHOST votes. ``invalidate_messages`` drops only edges
        touching the point — but a claim's influence reaches its neighbors
        through its operators' SIBLING edges (op1→B carries A's message into
        B; the edge does not touch A). After A is terminal, op1 is degenerate
        (skipped as a factor) so it never re-runs to zero op1→B — yet
        _update_claim_posterior consumes the stale persisted message and B
        stays boosted (the 0.5503 ghost in the #2422 E2E repro). Dropping
        every operator-connected edge's message makes warm-start recompute the
        whole neighborhood instead of reusing seeds computed under the dead
        claim's factor context.

        Returns the number of edges whose messages were dropped.
        """
        if not point_ids:
            return 0
        rows = self.g.query(
            "MATCH (op:Point)-[conn:IMPL|NAND]->(p) "
            f"WHERE {epistemic_disjunction('p')} AND p.id IN $ids "
            "AND (op.is_operator = true OR op.op_type IS NOT NULL) "
            "WITH DISTINCT op "
            "MATCH (op)-[r:IMPL|NAND]->(x) "
            f"WHERE {epistemic_disjunction('x')} "
            "REMOVE r.msg_alpha, r.msg_beta, "
            "       r.back_msg_alpha, r.back_msg_beta "
            "RETURN count(DISTINCT r)",
            params={"ids": list(point_ids)},
        ).result_set
        count = int(rows[0][0]) if rows else 0
        if count:
            self._emit_edge_message_clear("operator-neighbourhood", point_ids)
        return count

    # ── #15147 S8: the non-persisting calculation arm ─────────────
    #
    # `run()` is a WRITE arm. It persists node posteriors and edge message
    # state (`_flush_cache`: `SET n.confidence`, `r.msg_alpha/beta`,
    # `r.back_msg_alpha/beta`) and the NEXT run consumes those messages as its
    # warm-start seeds (`_load_cache`: `ep.py:1411` in the issue's line
    # numbers). A what-if computed through `run()` therefore contaminates every
    # later belief calculation — including other decisions in flight — so a
    # `dry_run=` flag on `run()` would be a MODE of the writing path, one
    # forgotten branch away from a write. This is a separate arm instead, and
    # the separation is structural rather than conditional:
    #
    #   * every committed-write site is `_flush_cache`, `run()`'s evidence
    #     pre-write, the cache-less `_write_node`/`_write_message`/
    #     `_write_back_message` fall-backs, and `invalidate_*`. This arm calls
    #     NONE of them. The batch caches are always present (`_load_cache`
    #     creates all three unconditionally), which is what forces the message
    #     and node writes into memory instead of onto the graph.
    #   * the computation runs on a THROWAWAY sibling engine instance. Its
    #     caches, `_run_ep_version` snapshot and `_immutable_priors` belong to
    #     that object and die with it — nothing survives on the caller's engine,
    #     not even in memory, so the ordinary `run()` that follows cannot see
    #     this arm's cache or diagnostics.
    #   * the sibling is constructed with `emit=None`, so no journal record can
    #     be produced even if a future edit routed a write through it: the
    #     emitter is the only journal seam and it is absent by construction.
    #   * `ep_dirty` flags live outside `TortoiseEP` entirely (the SDK's
    #     `_mark_dirty` / the dream write-back), so this arm cannot touch them.
    #
    # The boundary condition: everything outside the caller's scope is CLAMPED
    # to the marginal the graph already commits for it (posterior-first, the
    # same preference `_read_node` uses), and is never recomputed. That is a
    # "fixed marginal at the cut": information flows into the scope from the
    # boundary's committed belief, but the interior cannot move the boundary.
    # It is deliberately NOT a silent cut — dropping the out-of-scope factors
    # would make the interior result an artefact of where the caller stopped
    # (the missing evidence would read as "no evidence"), and it is NOT an
    # intervention either: no node is SET to a value (a `do`-operation would be
    # a different request and would change the model, not query it). The
    # declared approximation is that a clamped marginal is not the boundary's
    # full distribution, so the correlation between a boundary variable and the
    # interior is discarded; on a graph with loops that is the same class of
    # approximation loopy BP already makes. No layer of the engine can attribute
    # the result to anything other than the calculation: the numbers are
    # returned with their basis marker, they are never written back, and EP
    # remains the only producer of `n.confidence`.
    #
    # Invalidation, and exactly how far it reaches. The returned basis carries
    # the graph-wide `:EpMeta.ep_version` epoch this scenario read, and the
    # epoch DOES advance on every write that dirties EP (`TortoiseSDK._mark_dirty`
    # / `_advance_ep_version`). ⛔ THAT IS NECESSARY BUT NOT SUFFICIENT, measured:
    # a scenario depends on the model's SHAPE as well as on EP's dirty flags, and
    # the epoch does not move on every write that changes that shape.
    # ⛔ #15691 RE-MEASURED WHICH WRITES THOSE ARE, and it narrowed the family
    # sharply: `_update_entity` now marks the claims a written record supports, so
    # `update_knowledge(op_id, direction=...)` — a MODEL-SHAPE write on a record a
    # factor READS — DOES advance the epoch (measured: +1). What is still outside
    # it: a write to a NON-`:Point` record with no dependent claim (measured: an
    # :Event no Point is about, `update_knowledge(<eid>, subject=…)` → epoch
    # unchanged); a `status` flip, which takes the door's own LIFECYCLE arm — a
    # pre-loop `SET` whose key is then stripped from the props bag, so it is not a
    # landing and marks nothing (measured: `update_knowledge(<a claim a factor
    # reads>, status='deprecated')` left the epoch put while the answer moved; a
    # filed gap (#15792) — see below for why landing it is not a free
    # fix); the pre-existing `:Point`-anchored gap (#7927), so a direction revise
    # on an operator whose inputs are ALL non-`:Point` still marks nothing; and —
    # the far more common case — (b) below, the ORDINARY RECOMPUTE, which
    # persists the posteriors the clamp READS and leaves `ep_version` alone.
    # ⛔ Treat the (b) INVARIANT — a persisted recompute moves the answer and
    # leaves the epoch — as the claim, not a digit; the readings are of ONE graph,
    # taken before this file's fixture created `:EpMeta` at `_FIXTURE_EPOCH`, and
    # they also move with the engine's `tol` / `n_quad`. A three-digit reading
    # that no longer reproduces is the class of false record this field was
    # rewritten to remove, so the propagated string quotes none.
    # Status, direction, weight, labels and `claimClass` are all inputs this arm
    # reads, and the epoch tracks only SOME of the writes that change them — the
    # promote path and (since #15691) the props door's dependent claims do
    # advance it, while a write with no dependent claim and an operator whose
    # whole factor is non-:Point do not. See the door-by-door note on the
    # propagated string below.
    #
    # So a caller building the S9 reuse cache must key on MORE than this basis
    # supplies: the epoch catches EP-dirtying writes and the model edits that
    # land on a record something depends on, but NOT every model edit, and a key
    # of `(scope_key, ep_version, seed, max_iter, tol)` alone will serve a stale
    # what-if as current belief. The basis therefore reports its own limits
    # (`invalidates_on` / `does_not_invalidate_on`) instead of claiming
    # sufficiency, and carries the two limits it can (`max_iter`, `tol`) — the
    # model-shape stamp is the cache's own design decision, tracked on the S9
    # surface rather than invented here.
    #
    # ⛔ AND A SECOND GAP, measured: an ordinary `run()` DOES NOT ADVANCE THE
    # EPOCH. This module never writes `:EpMeta.ep_version` — it only reads it
    # (`_graph_ep_version`, `_flush_cache`'s stale-run guard) — and the SDK's
    # recompute path (`_compute_confidence` -> `ep.run`) never calls `_mark_dirty`.
    # So a cache keyed on the epoch is stale after the single most common EP
    # action, a recompute. Measured on this tree with `:EpMeta.ep_version = 41`:
    # `scenario([bnd, mid])` -> `sdk._compute_confidence(anchors=["mid"],
    # max_hops=2)` (13 iterations, persisted) -> `scenario([bnd, mid])` gave
    # 0.6501600052419853 -> 0.6502049379194884 with the epoch still 41 and every
    # field of the documented key identical. `invalidates_on` must therefore name
    # only what the epoch actually tracks (the SDK writes that call `_mark_dirty`),
    # which is why it no longer claims to catch run()'s own posteriors.

    #: The boundary discipline `scenario()` applies, reported in its basis.
    SCENARIO_BOUNDARY_MODE = "clamped-committed-marginal"

    #: What the boundary clamp costs, stated where the caller reads it.
    SCENARIO_APPROXIMATION = (
        "boundary variables are clamped to their committed marginal: evidence "
        "flows into the scope from the boundary's current belief, the interior "
        "never moves the boundary, and the correlation between a boundary "
        "variable and the interior is discarded (a marginal is not a full "
        "distribution) — the same class of approximation as loopy BP itself"
    )

    #: What `basis["ep_version"]` DOES invalidate — and, below, what it does not.
    #: Reported because a reuse cache that keys on the epoch alone is stale on the
    #: second family; the measurement is in the section comment above.
    SCENARIO_INVALIDATES_ON = (
        "the SDK writes that advance :EpMeta.ep_version — through `_mark_dirty` "
        "or `_advance_ep_version` (create_point stamps the epoch directly). Read "
        "the two entries below for what that does NOT cover; it is narrower than "
        "\"any change to the model\""
    )
    SCENARIO_DOES_NOT_INVALIDATE_ON = (
        "(a) MODEL-SHAPE WRITES THE EPOCH DOES NOT TRACK. Three shapes, and the "
        "epoch misses each for its own reason. (i) A write to a NON-`:Point` "
        "record that PARTICIPATES IN NO FACTOR: nothing is computed from it, "
        "so there is nothing to re-mark — measured, `update_knowledge(<an "
        ":Event no Point is about and that carries no `IMPL|NAND` edge>, …)` "
        "leaves `ep_version` unchanged. ⛔ THE BOUNDARY IS PARTICIPATION, NOT "
        "LABEL: all four epistemic labels are factor participants (#7853), so "
        "a non-`:Point` node EP DOES read (`:Subject`/`:Object`/`:Event` joined "
        "to a claim by `IMPL|NAND`) is a change this calculation READS and the "
        "epoch does NOT see it — the same #7927 `:Point`-anchored gap as (ii) "
        "below. Measured: an `:Event` with an `IMPL` edge to a live claim "
        "carried a computed `confidence` (0.593360124033987) and a "
        "`lastDreamedAt`, a props write to it left `ep_version` unchanged with "
        "no root dirty, and the next `run()` moved the claim's posterior "
        "(0.732902212346022 → 0.732997536418575). The `status` arm is no "
        "exception: a flip on a non-`:Point` factor input (EP reads it via "
        "`_live_only`) LANDS through the props arm and is untracked exactly "
        "like (iii). (ii) A `:Point` write "
        "whose marking resolves to an "
        "operator with no `:Point` target (the #7927 `:Point`-anchored gap "
        "below) — the write IS a change this calculation reads, and the epoch "
        "does NOT see it. (iii) A `status` flip, which takes the door's own "
        "lifecycle arm (see below). ⛔ The SCOPE is therefore NOT 'no-ops': (ii) "
        "and (iii) are real model-shape changes the epoch misses. "
        "⛔ THE PROPS DOOR IS NO LONGER A BLANKET EXAMPLE (#15691): "
        "`_update_entity` now calls `_mark_dirty` for a written record's "
        "dependent claims — the claim itself for a :Point write, plus the "
        "about*-linked claims — so a direction revise "
        "on a record a factor READS does advance the epoch (measured: +1) WHEN "
        "that factor reaches at least one :Point claim — the "
        "pre-existing `:Point`-anchored root gap is unchanged (#7927), so a "
        "direction revise on an operator whose inputs are ALL non-`:Point` "
        "(`:Subject`/`:Object`) still marks nothing, and that case is untracked "
        "exactly as before. It advances the epoch the same way the PROMOTE door "
        "does (`_promote_point` calls `_mark_dirty`). ⛔ A `status`-ONLY CALL "
        "DOES NOT: it takes the door's own LIFECYCLE arm (a pre-loop "
        "`SET n += $s` whose key is then stripped from the props bag), so it "
        "records no landing at all — measured: `update_knowledge(<a claim a "
        "factor reads>, status='deprecated')` moved the answer and left "
        "`ep_version` put. A call that carries the flip BESIDE other props "
        "reaches the same outcome by a SECOND route, and that one is not "
        "obvious: the other props DO land (measured: `status='deprecated', "
        "content=…` stored the new content and left `ep_version` at 5), the "
        "claim resolves as its own root, and `sdk._claims_only` then DROPS it "
        "because the same call terminalized it — so the belief network is "
        "left unmarked BY DESIGN, not because nothing landed. That is a KNOWN "
        "GAP (#15792), not an exemption: landing it is not a free "
        "fix. The flip TERMINALIZES the claim, whose own flag `_mark_dirty` "
        "correctly CLEARS (terminal points are never persisted) — but the "
        "reverse-BFS also flags its LIVE factor-mates, and their factor goes "
        "degenerate once the terminal input is stripped (a factor needs two "
        "participating live inputs), so THOSE roots survive a converged local "
        "AND a full pass (measured) — the permanent-root class this repo treats "
        "as #2422. Filed as #15792 rather than absorbed. (The same degenerate-"
        "factor retention exists on the sweep side alone, before any marking: "
        "#15799.) "
        "What a cache must not assume "
        "is that the epoch is "
        "SUFFICIENT: a write with no dependent claim is still untracked, and (b) "
        "below is the far more common one. A reuse cache keyed on the epoch "
        "alone will serve a stale scenario as current belief; it must also "
        "cover the scope's model shape (status, direction, weight, labels, "
        "claimClass); "
        "(b) AN ORDINARY RECOMPUTE — `run()` / `_compute_confidence` persisting "
        "posteriors and edge messages does NOT advance the epoch, and the clamp "
        "READS those posteriors — so a cache keyed on the epoch is stale after "
        "the single most common EP action. The INVARIANT is what a reader should "
        "check, not a digit: two scenarios either side of a persisted recompute "
        "return DIFFERENT interior values while `ep_version` is unchanged and "
        "`scope_key` is identical. Reproduce it on this file's fixture via the "
        "SDK seam (`sdk._compute_confidence(anchors=[...], max_hops=2)`), which "
        "needs `require_calibration=False` here or the call raises on "
        "uncalibrated evidence before reaching the effect. ⛔ The exact numbers "
        "and iteration count depend on the engine's `tol` / `n_quad` and on the "
        "graph, so they are deliberately NOT quoted: an earlier revision pinned "
        "three-digit readings that no longer reproduced after the fixture moved, "
        "which is the same class of false record this field was rewritten to "
        "remove."
    )

    def scenario(self, scope, *, max_iter: int | None = None,
                 tol: float | None = None, seed: int = 0,
                 _overlay: dict | None = None,
                 _visible_ids: frozenset[str] | None = None,
                 _evidence: dict[str, tuple[float, float]] | None = None) -> dict:
        """Compute EP over a caller-supplied scope WITHOUT persisting anything.

        #15147 S8 — the non-persisting calculation arm. Computes the posterior
        of every node in ``scope`` from the committed graph, including DRAFT
        participants (the ``include_draft`` regime), while writing **no** node
        posterior, **no** edge message, **no** journal record and **no** dirty
        flag. The differential test that proves it is
        ``tests/test_15147_ep_scenario.py``.

        Args:
            scope: the node ids that form the calculation INTERIOR. This is
                the caller's scope, taken verbatim — no BFS expansion — so a
                caller composes "the decision's committed neighbourhood plus
                its drafts" and gets exactly that. Drafts are ordinary
                participants here: a draft with no belief of its own starts
                from the uniform :math:`Beta(1,1)`, which is the honest prior
                for "a candidate nobody has supported yet".
            max_iter: outer-iteration cap (default: this engine's). Must be
                >= 1: a zero-or-negative cap would run no iteration, so every
                number returned would be the committed belief restated as a
                scenario posterior, and the arm refuses that rather than label
                a prior it never computed (see ``Raises``). NOTE the deliberate
                asymmetry with ``run()``, which accepts ``0`` silently: ``run()``
                writes back approximations of the same values, whereas this arm
                PUBLISHES them as its answer.
            tol: convergence threshold (default: this engine's).
            seed: seed for the factor-order shuffle. The arm uses a LOCAL
                :class:`random.Random`, never the module-global stream — an
                ordinary ``run()`` after a scenario therefore draws the same
                shuffle sequence it would have drawn before this arm existed.
                A fixed default keeps a scenario reproducible from its record.
            _evidence: caller-supplied Beta priors ``{node_id: (alpha, beta)}``
                merged OVER this engine's own evidence map for THIS call only
                (the map is copied, so neither map is mutated and no sibling
                engine sees the merge). For a caller that derived a prior in
                memory and must NOT persist it — e.g. ``_rank_options`` handing
                freshly sourced Points' tier priors to this non-persisting arm
                (#16990). Like every other input to this arm it writes nothing.

        Returns:
            A result dict: ``scope`` (the requested ids this call ANSWERED
            FOR — every id that both resolved and is a claim the arm may
            compute), ``nodes`` (per-id
            ``confidence``/``alpha``/``beta``/``effective_n``,
            plus ``draft`` and a per-node ``basis`` marker so a what-if number
            can never be read as a stored belief when a caller flattens it —
            ``"scenario"`` when the calculation derived the value (a factor
            wrote a message for the node, or the caller supplied a prior that is
            echoed back), ``"scenario-committed"`` when nothing in this call
            reached it and nothing was supplied, so the graph's committed belief
            is reported instead — a persisted ``baseline_set`` prior included,
            since a stored fact is not a derived one), ``iterations``,
            ``converged``, ``truncated`` (always False
            — the scope is explicit, so no degeneration guard is involved),
            ``basis`` (kind, boundary mode, the
            approximation, ``ep_version`` before/after and whether it stayed
            stable, ``scope_key``, seed, factor count, the ``max_iter``/``tol``
            it ran under, and — because the epoch does not track every write
            that changes the model's shape — the explicit ``invalidates_on`` /
            ``does_not_invalidate_on``
            limits of that epoch. A reuse cache must cover the model's shape too;
            see the section comment above for the measurement).

            Two channels report the requested ids that are NOT in ``scope``,
            so neither is silently dropped and ``scope`` is never read as "all
            the ids I asked about":

            * ``unresolved`` — the id names no epistemic node.
            * ``non_participating`` — the id names a node this arm may not
              compute: an operator-shaped node (``is_operator: true``, #9269) or
              a claim ENDED on either axis (terminal status / ``outdated`` /
              the position axis, #2422/#13034). ``run()`` ignores exactly these
              ids, so computing one here would attribute to this arm a number it
              did not derive.

            ``basis["scope_key"]`` is derived from the REQUESTED scope, not
            from the computed subset: two calls that ask different questions must
            not share a cache key merely because the difference was filtered out,
            or a reuse cache would serve one call's answer — including its
            ``non_participating``/``unresolved`` lists — to the other.

        Determinism: two calls with the same committed graph, scope, seed and
        limits return equal results. No aggregate/roll-up number is produced
        (#11934): ranking is the caller's read over the per-node values.

        Raises:
            ValueError: ``max_iter`` (or this engine's default) is below 1.
        """
        interior = list(dict.fromkeys(scope))
        # Resolve the limits ONCE, before either exit, so the empty-scope basis
        # reports the limits THIS CALL ran under instead of the engine's
        # defaults. (Measured before this fix: `scenario([], max_iter=5,
        # tol=1e-2)` reported 50 and 1e-06 while the non-empty path reported
        # 5 and 0.01 — two calls differing only in their limits were
        # indistinguishable in the very fields a reuse cache keys on.)
        run_max_iter = self.max_iter if max_iter is None else max_iter
        run_tol = self.tol if tol is None else tol
        # A cap below 1 runs NO iteration, so every in-scope number would be the
        # committed belief re-published as a scenario posterior — the arm would
        # label a prior it never computed, which is the same defect class this
        # arm refuses for non-participants. `run()` shares the unvalidated
        # parameter, but it WRITES BACK approximations of the same values where
        # this arm PUBLISHES them as its answer; refusing here is contained to
        # the new surface and cannot make the two arms disagree on valid input.
        if run_max_iter < 1:
            raise ValueError(
                "scenario(): max_iter must be >= 1, got "
                f"{run_max_iter!r}. A zero-or-negative cap runs no iteration, "
                "so every returned number would be the committed belief "
                "restated as a scenario posterior."
            )
        if not interior:
            ep_before = self._graph_ep_version()
            ep_after = self._graph_ep_version()
            return {
                "scope": [], "nodes": {}, "iterations": 0,
                "converged": True, "truncated": False,
                "boundary": {"mode": self.SCENARIO_BOUNDARY_MODE,
                             "count": 0, "ids": []},
                "skipped_factors": [], "unresolved": [],
                "non_participating": [],
                "basis": {
                    "kind": "scenario",
                    "boundary": self.SCENARIO_BOUNDARY_MODE,
                    "approximation": self.SCENARIO_APPROXIMATION,
                    "ep_version": ep_before,
                    "ep_version_after": ep_after,
                    "ep_version_stable": ep_before == ep_after,
                    "scope_key": None, "seed": seed,
                    "iterations": 0, "converged": True, "factors": 0,
                    "max_iter": run_max_iter, "tol": run_tol,
                    "invalidates_on": self.SCENARIO_INVALIDATES_ON,
                    "does_not_invalidate_on": self.SCENARIO_DOES_NOT_INVALIDATE_ON,
                },
            }
        # A THROWAWAY sibling: `self` is only read for its parameters. The
        # absent emitter is what makes "no journal record" structural. Fixed
        # evidence priors ARE carried: `run()` merges `self._evidence` into its
        # run-scoped evidence, so a scenario on the same engine must see them too
        # or the two arms disagree about the same node. A DICT COPY, for the same
        # reason `run()` copies: `__init__` only stores it, so nothing is
        # written, and no later mutation of this engine's map can reach a sibling.
        scenario_evidence = {**dict(self._evidence), **(_evidence or {})}
        work = TortoiseEP(
            self.proj, damping=self.damping, n_quad=self.n_quad,
            max_iter=run_max_iter,
            tol=run_tol,
            evidence=scenario_evidence, emit=None,
        )
        if _overlay is None:
            _provider = getattr(self, "_record_overlay_provider", None)
            if not callable(_provider):
                _provider = getattr(
                    self.proj, "_record_overlay_provider", None)
            if callable(_provider):
                _overlay = _provider(interior)
        if _overlay is not None:
            work._scenario_overlay = _overlay
        return work._scenario_compute(interior, seed=seed, visible_ids=_visible_ids)

    def _scenario_compute(self, interior: list[str], *, seed: int,
                          visible_ids: frozenset[str] | None = None) -> dict:
        """The scenario body — runs ONLY on the throwaway sibling.

        Private on purpose: it mutates this instance's batch caches, which is
        safe exactly because the instance is never the caller's engine.
        """
        import hashlib  # local: this module's import surface stays unchanged

        ep_before = self._graph_ep_version()
        # The scope the CALLER asked about, before participation filtering. The
        # cache key is derived from this rather than from the computed subset, so
        # two calls asking different questions cannot share a key merely because
        # the difference was filtered out of `interior`.
        requested_scope = list(interior)
        # ── PARTICIPATION FIRST (#9269 / #2422) ─────────────────────────────
        # `run()` never makes this decision for a caller-named id: it derives its
        # working set from `_affected_claims`, whose operator-mediated and
        # direct-edge arms apply `_non_operator` to the far endpoint (#9269) and
        # whose terminal strip removes ended claims (#2422), so a non-participant
        # cannot reach `_update_claim_posterior`. A scenario's scope is taken
        # VERBATIM, so the same rules have to be applied HERE. Without this an id
        # that merely RESOLVES is published as a computed node — MEASURED on the
        # pre-fix tree: an `is_operator: true` scope id came back as
        # `confidence 0.5, basis "scenario"` (a claim posterior for a node that
        # is not a claim), and a `superseded` claim came back as a computed node
        # at all, while `run()` on those same ids correctly reported
        # `affected=[]`. The committed-belief fallback further down preserves the
        # VALUE of an unconstrained claim, but that is a different question: it
        # still emits a non-participant as if the arm were the source of the
        # number.
        participating, resolved = self._scenario_participants(interior)
        # `unresolved` keeps its documented meaning (the id names NO epistemic
        # node); a node that EXISTS but may not be computed is a DIFFERENT
        # verdict and gets its own channel, so neither is silently dropped.
        unresolved = [cid for cid in interior if cid not in resolved]
        non_participating = [cid for cid in interior
                             if cid in resolved and cid not in participating]
        interior = [cid for cid in interior if cid in participating]
        interior_set = set(interior)
        # #6105: a LOCAL sink — the read-only-scope rule is that this call does
        # not touch `self._last_skipped_factors`; a local list is still honest
        # about what the assembly dropped.
        skipped: list[dict] = []
        factors = self._affected_factors(
            interior_set, include_draft=True, skipped=skipped,
            present_labels=getattr(self, "_participant_labels", None),
        )
        if visible_ids is not None:
            # The boundary is derived after the caller chose the interior.
            # A hidden factor or modifier invalidates the entire overlay.
            involved = interior_set | {node for op, _, inputs, *_ in factors
                                       for node in (op, *inputs)}
            if (not involved.issubset(visible_ids) or
                    claims_with_hidden_incident_edges(self.g, list(involved), visible_ids)):
                raise ValueError("Incomplete visibility for scenario")
        participants: set[str] = set()
        for _op_id, _op_type, inputs, *_rest in factors:
            # `|=` rather than `participants.update(inputs)`: `tools/sdk_privatise.py
            # --check` is a RATCHET on untyped `.update(` receivers (`update` is a
            # retired public SDK name) and this file had none at the baseline. A set
            # is not an SDK method, so the call is CONVERTED rather than renamed.
            participants |= set(inputs)
        # #9275: a NULL factor INPUT that SENDS is refused with the engine's own
        # typed error, exactly as `run()` does — `sorted()` over a set holding
        # `None` raised a bare `TypeError: '<' not supported between instances of
        # 'str' and 'NoneType'`, so the caller lost the documented refusal and its
        # repair recipe. A receive-only NULL is exempt there and is simply not
        # addressable as a boundary id here.
        if any(self._null_input_sends(f) for f in factors):
            raise self._unaddressable_claim_error("a factor's inputs")
        # #9275 / `run()`'s own guard (ep.py:3752-3758): a hand-written graph can
        # carry an id that is not a string (a numeric id is addressable and
        # legitimately runnable), and a mixed-type ordering would raise a bare
        # `TypeError: '<' not supported between instances of 'int' and 'str'`
        # HERE — after the whole solve, in a call that promises a result dict.
        boundary = sorted((i for i in participants - interior_set
                           if i is not None), key=str)

        nodes: dict[str, dict] = {}
        iterations = 0
        converged = True
        try:
            # Load the interior AND the boundary in one pass: the boundary's
            # committed NUMBERS are needed to clamp it, but its committed
            # MESSAGES are equally load-bearing — the cavity arithmetic reads
            # the message that lives on the cut edge, and a missing message
            # would be read as zero (an un-evidenced edge) rather than as the
            # last calculation's value.
            self._load_cache(
                interior_set | set(boundary),
                skip_ep_version=True,
                prune_labels=True,
            )
            # Defensive only: `interior` is already `participating` and every
            # participating id resolved, so this adds nothing on a healthy graph —
            # it keeps the fail-closed path if a node vanishes between the reads.
            unresolved += [cid for cid in interior
                           if cid not in self._node_cache
                           and cid not in unresolved]
            live_interior = [cid for cid in interior if cid in self._node_cache]
            # The write record the fallback below reads, owned for exactly the
            # duration of this solve (dropped in the `finally` with the caches).
            self._scenario_touched: set[str] = set()
            # Clear disabled slots in this private cache before clamping writes.
            regular_factors, me_factors = self._prepare_factors(factors)
            # #16404: canonical order BEFORE the seeded shuffle. The shuffle's
            # permutation has to be a function of the seed alone; when it also
            # inherited the store's row order, the same decision ranked ~4e-9
            # apart on the record-hydrated arm and its FalkorDB twin — the
            # float sum moved because the message order did.
            regular_factors = sorted(regular_factors,
                                     key=self._canonical_factor_key)
            me_factors = sorted(me_factors, key=self._canonical_factor_key)
            # Clamp: the boundary keeps the belief the graph already commits.
            # `_load_cache` hydrates `ep_alpha/ep_beta` AND piggybacks the
            # posterior-first committed belief into `_committed_cache`, saving
            # two redundant 4-label sweeps (#16586).
            if boundary:
                self._clamped_boundary = set(boundary)
                for _nid in boundary:
                    if _nid in self._committed_cache:
                        self._node_cache[_nid] = self._committed_cache[_nid]
            # Explicit baselines are IMMUTABLE evidence priors (the SDK
            # hydrates them as `run(evidence=…)` on every canonical pass). This
            # arm applies the same rule in memory: without it a baseline'd
            # INTERIOR claim would be recomputed from messages alone and drift
            # from the belief the graph holds.
            baseline_evidence = {
                cid: self._node_cache[cid]
                for cid in self._immutable_priors
                if cid in interior_set and cid in self._node_cache
            }
            # #330: CONSTRUCTOR evidence applies on EVERY pass, and it OUTRANKS a
            # persisted baseline for the same claim. That precedence is not
            # inferred from `run()`'s `run_evidence.update(evidence)` — an
            # EXPLICIT call-level `evidence=` argument does override, by design —
            # it is read from the SDK's CANONICAL hydration, which is what this
            # arm mirrors: `_hydrate_evidence` (sdk.py:42673) loads the
            # graph's `baseline_set=true` rows with `if pid not in self._evidence`,
            # so the persisted baseline only fills claims the CONSTRUCTOR did not
            # already name. Hence baseline FIRST and constructor SECOND below.
            # ⛔ A review round claimed the opposite and cited
            # `run_evidence.update(evidence)` for it; that is true of an explicit
            # call argument and false of the canonical path, and adopting it would
            # have made one engine report two numbers for one belief.
            # ⛔ A `{**a, **b}` merge, NOT `a.update(b)`: `tools/sdk_privatise.py
            # --check` is a ratchet on untyped `.update(` receivers and this file
            # had none at the baseline.
            # The caller's OWN priors, kept separate from the persisted
            # baseline: both take the same precedence in `prior_evidence` below,
            # but they are not the same provenance — one is an input this call
            # was handed, the other is a fact stored on the graph — and the
            # per-node `basis` marker has to tell them apart.
            constructor_priors = {
                cid: self._evidence[cid]
                for cid in self._evidence
                if cid in interior_set
            }
            prior_evidence = {**baseline_evidence, **constructor_priors}
            # The value a node carries while NO assembled factor has moved it,
            # resolved ONCE (one batched read) because it is re-applied inside
            # the iteration loop below, not only at the end.
            #
            # ⛔ Why inside the loop. `_update_claim_posterior` rebuilds a node
            # from its message slots alone, so a node no factor writes to would
            # become Beta(1,1) at the end of the FIRST iteration — and the next
            # factor pass would compute its OUTGOING messages from that
            # fabricated uniform, answering its neighbours with a belief the
            # graph does not hold. MEASURED on the pre-fix tree (`S` committed
            # `(9,1)=0.9`, `T` uniform, one `IMPL direction='->'` S->T, which
            # writes no message to its source):
            #
            #     scenario([S, T])  -> S 0.900 ("scenario-committed"), T 0.5000003
            #     scenario([T])     -> T 0.6501732   (S clamped as a boundary)
            #     scenario([S, T], max_iter=1) -> T 0.5867159  (iteration 1 DID
            #                                     use the committed 9.0)
            #
            # — i.e. the published option and the propagation that produced the
            # outcome disagreed, and adding the option to the scope moved its own
            # outcome by 0.15.
            _fallback_src = self._committed_cache
            fallback = {
                cid: constructor_priors.get(
                    cid,
                    _fallback_src.get(cid, self._node_cache.get(cid, (1.0, 1.0))))
                for cid in live_interior
            }
            rng = random.Random(seed)  # NEVER the module-global stream
            # ⛔ SEED the pin BEFORE the first factor pass. The re-pin below runs
            # only after a posterior update, so without this the FIRST pass
            # derives its messages from `_load_cache`'s `ep_alpha/ep_beta` while
            # the arm REPORTS the posterior-first value — the reported/propagated
            # split the in-loop pin exists to close, one iteration earlier
            # (#15199). MEASURED on the pre-fix tree, `B` with `ep=(9,1)` and
            # `posterior=(1,9)`, one `IMPL direction='->'` B->T, `max_iter=1`:
            #     scenario([B, T]) -> B 0.100 "scenario-committed", T 0.5867159
            #     scenario([T])    -> T 0.4132841  (B clamped to that same 0.1)
            # — the same question answered two ways, differing by 0.173.
            for cid, _ab in fallback.items():
                self._node_cache[cid] = _ab
            self._active_evidence = prior_evidence
            if live_interior:
                for _iteration in range(self.max_iter):
                    prev = {cid: self._node_cache.get(cid, (1.0, 1.0))
                            for cid in live_interior}
                    rng.shuffle(regular_factors)
                    # Per-pass operand-scale register for the n-ary delivery
                    # test; `_update_factor` fills it as it does the arithmetic.
                    self._pass_scales = {}
                    for op_id, op_type, input_ids, weight, label, direction in regular_factors:
                        self._update_factor(op_id, op_type, input_ids, weight,
                                            label, direction)
                    if me_factors:
                        self._update_mutually_exclusive_factors(
                            me_factors, prior_evidence)
                    # ONLY the interior is recomputed — that IS the clamp: a
                    # boundary node never enters this loop, so its cache entry
                    # stays the committed marginal loaded above.
                    for cid in live_interior:
                        self._update_claim_posterior(cid, prior_evidence)
                    # Re-pin every node no factor has moved YET, so the next
                    # factor pass derives its outgoing messages from the belief
                    # the node actually carries instead of the uniform
                    # `_update_claim_posterior` just rebuilt from empty natural
                    # parameters. Read live: a node that receives its first
                    # message in a later iteration stops being pinned.
                    for cid, _ab in fallback.items():
                        if cid not in self._scenario_touched:
                            self._node_cache[cid] = _ab
                            self._tilt_cache[cid] = (0.0, 0.0)
                    max_change = 0.0
                    for cid in live_interior:
                        new_a, new_b = self._node_cache.get(cid, (1.0, 1.0))
                        old_a, old_b = prev.get(cid, (1.0, 1.0))
                        max_change = max(
                            max_change,
                            abs(new_a - old_a) / max(old_a, 1e-6),
                            abs(new_b - old_b) / max(old_b, 1e-6),
                        )
                    iterations = _iteration + 1
                    if max_change < self.tol:
                        converged = True
                        break
                else:
                    converged = False
            # A node is UNCOMPUTED when no message reached it from any factor
            # this call assembled AND nothing else speaks for it (an explicit
            # prior, an immutable baseline). `_update_claim_posterior` would
            # rebuild such a node from messages alone, land on Beta(1,1) = 0.5,
            # and silently discard the belief the graph commits — the #5566
            # drift ("recompute that node from empty natural parameters as
            # Beta(1,1) and discard its persisted prior") this arm already
            # refuses for `baseline_set` claims. Those report the committed
            # belief instead, at the LOWEST precedence so an explicit prior or
            # an immutable baseline still outranks it. A read, never a write.
            #
            # ⛔ The test is "a factor WROTE a message for it", not "forms no
            # factor" and NOT "has a cache slot". A node can be a factor
            # PARTICIPANT and still receive nothing: a single-input operator is
            # appended as a factor and `_update_factor` returns immediately, a
            # `direction='->'` factor writes only to its TARGET (the common
            # option->outcome wiring) so its SOURCE receives nothing, `'-'` and
            # n-ary `'-'` write to neither end, and a factor skipped as
            # degenerate writes nothing at all. `participants` is built from the
            # ASSEMBLED factors, so gating on it MEASURED a bare 0.5 for a
            # committed 0.9.
            # ⛔ And the cache KEY is not the record either: `_load_cache`
            # manufactures a `(0.0, 0.0)` slot for every incoming edge even when
            # the edge carries no message (`coalesce(r.msg_alpha, 0.0)`), so
            # key-membership counts a node nothing ever reached — MEASURED: a
            # committed `0.2` came back as `0.5` stamped `basis: "scenario"`.
            # The WRITE is the event, so `_write_message` / `_write_back_message`
            # record it in `_scenario_touched` while this arm owns that set.
            #
            # Applied AFTER the solve, because "did anything move this node" is
            # only knowable then: injecting the committed belief as EVIDENCE
            # before the loop let a leftover persisted message ride along with
            # it, which is neither the committed belief nor a number any
            # assembled factor produced.
            # ⛔ `prior_evidence` is NOT part of the test. A claim the caller
            # supplied a prior for is still UNTOUCHED when no assembled factor
            # wrote a message for it, and `_update_claim_posterior` sums every
            # LOADED slot too — so exempting it let a message persisted for an
            # operator this scope never assembled (or one skipped as degenerate)
            # ride along on top of the prior. MEASURED: committed `(2,8)=0.2`,
            # `evidence={'scn-sk': (2, 8)}` (which must be a no-op) and a skipped
            # operator's persisted `msg_alpha=5.0` → `(7,8)=0.4667` stamped
            # `basis: "scenario"`, while the SAME result dict reported
            # `skipped_factors: ['scn-sk-op']` and `factors: 0`. A `baseline_set`
            # twin went `(7,1)+(5,0)=(12,1)` → `0.9231`. For a node nothing moved,
            # the only things that speak for it are the caller's own prior and the
            # graph's committed belief, in that order.
            touched = getattr(self, "_scenario_touched", set())
            for cid in live_interior:
                if cid not in touched:
                    self._node_cache[cid] = fallback[cid]

            draft_ids = self._draft_cache & set(live_interior)
            nodes = {}
            for cid in live_interior:
                # Python floats, not whatever the cache holds. `tilted_moments`
                # (`quadrature.py`) is vectorized numpy and returns numpy scalars;
                # they flow through `moments_to_beta` -> `_write_node` into
                # `_node_cache`, so this arm's output dict mixed `np.float64` and
                # `float` depending on whether a node was recomputed or read from
                # the committed fallback. `_read_committed_beliefs` already casts
                # on its way out; this is the same boundary, cast the same way.
                # (`json.dumps` never broke on this — `np.float64` subclasses
                # `float` — so it was a type impurity, not a serialisation bug.)
                a, b = (float(v) for v in self._node_cache.get(cid, (1.0, 1.0)))
                total = a + b
                # Provenance, not key-membership: a caller-SUPPLIED prior
                # is this call's own input; a persisted `baseline_set`
                # prior is a fact stored on the graph, and is reported as
                # such even though both enter `prior_evidence` alike.
                computed = cid in touched or cid in constructor_priors
                nodes[cid] = {
                    # The same mean `_flush_cache` mirrors into
                    # `n.confidence`; here it is a number in a dict and goes
                    # nowhere else.
                    "confidence": (a / total) if total > 0 else 0.5,
                    "alpha": a,
                    "beta": b,
                    "effective_n": total,
                    "draft": cid in draft_ids,
                    # Per-node so flattening a result cannot lose it.
                    # `"scenario"` = derived by this calculation;
                    # `"scenario-committed"` = no factor reached the node, so
                    # this is the belief the graph already commits, reported as
                    # a baseline for a what-if that had nothing to compute.
                    # Without the distinction a stored belief was
                    # indistinguishable from a derived one — MEASURED: every
                    # node said `"scenario"`, including one nothing reached.
                    "basis": "scenario" if computed else "scenario-committed",
                }
        finally:
            # Drop the in-memory working set. The sibling would take it to the
            # grave anyway (it is constructed for this one call), so this is a
            # DEFENSIVE discard, not an observable property — nothing outside
            # this call can see the sibling's caches, and no test can assert
            # they are gone. Stated as what it is rather than as "assertable"
            # (#15151 round 6, P2).
            self._scenario_touched = None
            self._pass_scales = None
            self._clear_caches()

        ep_after = self._graph_ep_version()
        # A TOTAL, type-distinguishing encoding. `sorted()` alone raised
        # `TypeError: '<' not supported between instances of 'int' and 'str'` on a
        # scope carrying a non-str id — which is reachable, because a caller
        # composing `scope` from partially-populated records gets `None`/ints,
        # and the `unresolved` channel is documented to REPORT such ids rather
        # than refuse them. `repr` under a type tag also keeps `1` and `"1"`
        # distinct, which a bare `map(str, …)` would merge back into the very
        # cache-key collision this change closed.
        scope_key = hashlib.sha256(
            "\n".join(sorted(
                f"{type(cid).__name__}:{cid!r}" for cid in requested_scope
            )).encode("utf-8")
        ).hexdigest()[:16]
        return {
            "scope": [cid for cid in interior if cid in nodes],
            "nodes": nodes,
            "iterations": iterations,
            "converged": converged,
            "truncated": False,
            "boundary": {"mode": self.SCENARIO_BOUNDARY_MODE,
                         "count": len(boundary), "ids": boundary},
            "skipped_factors": skipped,
            "unresolved": unresolved,
            # Scope ids that NAME a node this arm may not compute (operator-shaped
            # or ENDED). Untouched by the call and reported rather than dropped —
            # `run()` ignores them for the same reason, so publishing one as a
            # computed `basis: "scenario"` posterior would attribute to the arm a
            # number it did not derive.
            "non_participating": non_participating,
            "basis": {
                "kind": "scenario",
                "boundary": self.SCENARIO_BOUNDARY_MODE,
                "approximation": self.SCENARIO_APPROXIMATION,
                "ep_version": ep_before,
                "ep_version_after": ep_after,
                # A concurrent write mid-scenario means the inputs were read
                # across two epochs. Reported, not hidden: the numbers are
                # still a valid calculation, but not a single-epoch snapshot.
                "ep_version_stable": ep_before == ep_after,
                "scope_key": scope_key,
                "seed": seed,
                "iterations": iterations,
                "converged": converged,
                "factors": len(factors),
                "max_iter": self.max_iter, "tol": self.tol,
                "invalidates_on": self.SCENARIO_INVALIDATES_ON,
                "does_not_invalidate_on": self.SCENARIO_DOES_NOT_INVALIDATE_ON,
            },
        }

    def _scenario_participants(self, ids: list[str]
                               ) -> tuple[set[str], set[str]]:
        """Split caller-supplied scenario scope ids into participants/resolved.

        Returns ``(participating, resolved)`` — the first is the SUBSET that is a
        claim this arm may compute, the second is EVERY scope id that names an
        epistemic node. They differ exactly by the two filters below, so bind them
        in that order: ``participating`` is the narrower set.

        The participation test is the engine's own pair, in one batched,
        id-anchored sweep per label (so the per-(label, property) index anchors
        each probe):

        * ``_non_operator`` (#9269) — an ``is_operator = true`` node (and any
          out-of-contract spelling the calibration gate also rejects) is not a
          CLAIM. Absence-or-false, so a legacy property-absent Point and the
          hybrid ``op_type`` shape stay admitted.
        * ``_terminal_excluded`` (#2422/#13034) — a claim ENDED on either axis
          (terminal status, the legacy ``outdated`` flag, or the position axis
          ``isClosed`` / a terminal ``pipelineSlot``) never participates.

        ⛔ Drafts are deliberately NOT excluded: they participate by design,
        which is the entire point of the arm (``include_draft=True``).

        ⛔ Why this sweep exists at all. ``run()`` applies both rules while
        BUILDING its affected set — ``_affected_claims`` filters the far
        endpoint of every operator-mediated and direct-edge arm, and strips
        terminal/draft inputs — so it never has to decide them for an id the
        CALLER named. A scenario's scope is taken VERBATIM, so without this
        check an operator-shaped or ended id is loaded and published as a
        computed node: MEASURED, an ``is_operator: true`` scope id came back as
        ``confidence 0.5`` stamped ``basis: "scenario"`` — a claim posterior for
        a node that is not a claim — while `run()` on the same id reported
        ``affected=[]``.
        """
        resolved: set[str] = set()
        participating: set[str] = set()
        participant_labels: list[str] = []
        overlay_labels: set[str] = set()
        remaining = list(dict.fromkeys(ids))
        if not remaining:
            self._participant_labels = participant_labels
            return participating, resolved
        # A node carries exactly one epistemic label, so stopping at the first
        # label that resolves matches the per-seed sweep's stop-at-first result.
        for _label in EPISTEMIC_LABELS:
            if not remaining:
                break
            rows = self._hop_query(
                f"MATCH (n:{_label}) WHERE n.id IN $ids "
                f"RETURN n.id, "
                f"(({_non_operator('n')}) AND ({_terminal_excluded('n.status')}))",
                {"ids": remaining}, hop=None,
                phase="scenario_participants", frontier_size=len(remaining),
            )
            label_had_participant = False
            for cid, participates in rows:
                resolved.add(cid)
                if participates:
                    participating.add(cid)
                    label_had_participant = True
            if label_had_participant:
                participant_labels.append(_label)
            remaining = [cid for cid in remaining if cid not in resolved]
        # #16404: hydrate any scope id missing from the FalkorDB cache from the
        # read-only truth-store overlay (record-first / evicted nodes).
        overlay = getattr(self, "_scenario_overlay", None)
        if remaining and isinstance(overlay, dict):
            ov_nodes = overlay.get("nodes") or {}
            ov_labels = overlay.get("labels") or {}
            for cid in remaining:
                props = ov_nodes.get(cid)
                if not isinstance(props, dict):
                    continue
                _lbl = ov_labels.get(cid) or "Point"
                if _lbl not in EPISTEMIC_LABELS:
                    continue
                resolved.add(cid)
                iso = props.get("is_operator")
                operator_shaped = not (iso is None or iso is False)
                ending = ending_axes(
                    props.get("status"), bool(props.get("outdated")),
                    is_closed=props.get("isClosed"),
                    stage_slot=props.get("pipelineSlot"))
                if not operator_shaped and not ending:
                    participating.add(cid)
                    # #16586 review P3: the label sweep above cannot see an
                    # overlay-only participant (it is absent from FalkorDB), so
                    # record its label HERE — `present_labels` is captured
                    # after hydration, or an overlay-only interior would prune
                    # every Batch 1/3 factor sweep.
                    overlay_labels.add(_lbl)
        participant_labels = [
            _label for _label in EPISTEMIC_LABELS
            if _label in participant_labels or _label in overlay_labels
        ]
        self._participant_labels = participant_labels
        return participating, resolved

    def _read_committed_beliefs(self, node_ids: list[str]
                                ) -> dict[str, tuple[float, float]]:
        """The belief the graph commits for each id, posterior-first.

        Mirrors `_read_node`'s preference (`posterior_*`, then `ep_*`, then the
        uniform fallback) in ONE batched, id-anchored sweep. #16586 replaced
        `scenario()`'s boundary-clamp call with `_committed_cache` populated in
        `_load_cache`; kept for direct callers and existing seam tests.
        """
        out: dict[str, tuple[float, float]] = {}
        if not node_ids:
            return out
        rows: list = []
        for _q in epistemic_label_queries(
            "MATCH (n:{label}) WHERE n.id IN $ids "
            "RETURN n.id, coalesce(n.posterior_alpha, n.ep_alpha, 1.0), "
            "       coalesce(n.posterior_beta, n.ep_beta, 1.0)"
        ):
            rows.extend(self._hop_query(
                _q, {"ids": list(node_ids)}, hop=None,
                phase="scenario_boundary", frontier_size=len(node_ids),
            ))
        for nid, a, b in rows:
            out[nid] = (float(a), float(b))
        overlay = getattr(self, "_scenario_overlay", None)
        if isinstance(overlay, dict):
            ov_nodes = overlay.get("nodes") or {}
            from .weights import point_prior_from_record_props

            for nid in node_ids:
                if nid in out:
                    continue
                props = ov_nodes.get(nid)
                if isinstance(props, dict):
                    _a, _b, _immutable = point_prior_from_record_props(props)
                    out[nid] = (float(_a), float(_b))
        return out

    def run(self, operator_ids: list[str], max_hops: int | None = 2,
            evidence: dict[str, tuple[float, float]] | None = None,
            include_draft: bool = False,
            warm_start: bool = False,
            gamma: float = 1e-3) -> tuple[int, bool]:
        """Run EP to convergence. Batch I/O avoids SQLite crashes (#6761).

        Args:
            operator_ids: operator node IDs to include — plain point IDs are
                also accepted as seeds: a plain seed runs the operator-less
                direct edges it participates in plus its operator-mediated
                neighborhood (#888 W5)
            max_hops: how far to extend the affected subgraph. int k = k BFS
                hops; None = the full connected subgraph from the seeds
                (#395 delta A — the unbounded regime carries a degeneration
                guard; when it fires, `_last_truncated` is set).
            evidence: optional {claim_id: (alpha, beta)} priors —
                merged with any evidence set at construction time.
                Evidence set at run() overrides per-claim.
            include_draft: when True, draft Points/operators participate in
                EP identically to live ones (#780 escape hatch — legacy
                behavior). Default False: drafts are excluded at ALL four
                factor-extraction call sites.
            warm_start (epic 903-C4, #1242): message censoring — the graph-
                persisted edge messages (msg_alpha/beta, back_msg_*) are the
                seed (loaded by _load_cache on every run); warm_start=True
                additionally SKIPS factor updates whose input-claim values
                changed by ≤ gamma since the factor last ran (bounded-error
                message censoring per Ihler et al., JMLR 2005 — the license
                for EFBP-style incremental reuse). The fast path
                (compute_confidence) never passes warm_start=True.
            gamma: the censoring threshold (message deltas ≤ gamma are
                skipped). Fixed, never recomputed per-iteration (EFBP
                pragmatic rule — exact bounds are not worth it).

        Returns the (iterations, converged) 2-tuple (unchanged contract —
        four destructuring callers). The run's affected-claim set is stashed
        on ``self._last_affected`` (assigned before the early returns so a
        vacuous run never leaves stale write-back state, #395 delta C); the
        degeneration guard's firing is stashed on ``self._last_truncated``;
        and every factor the run DROPPED (degenerate — a draft/terminal
        endpoint stripped it below 2 participating inputs — or a directional
        operator whose idx-0 source was stripped) is stashed on
        ``self._last_skipped_factors`` (#6105). A 2-tuple of (iterations,
        converged) cannot say "an arm of the graph contributed nothing", so a
        caller that must not read a healthy-looking run as evidence of
        coverage reads that list too.
        """
        # #395 (delta C): run-set diagnostics reset at entry, alongside the
        # cache lifecycle — a run that exits early must not report a previous
        # run's affected set / guard state.
        self._last_affected = set()
        self._last_truncated = False
        # #6105: dropped-factor diagnostics reset at entry, with the rest of
        # the run-set state — a vacuous run must never report a previous run's
        # skipped factors.
        self._last_skipped_factors = []
        # #1163: flush-guard diagnostics reset at entry (a vacuous run that
        # never loads a cache must not carry a previous run's skip flag).
        self._flush_skipped = False
        # #6211 (mode 2) review: the load-side EPOCH SNAPSHOT is reset with the
        # rest of the run-set state, and this one was missed. A REAL snapshot is
        # assigned only by `_load_cache` (`= self._graph_ep_version()`); the
        # only other writers are the constructor and this reset, both of which
        # write the -1 sentinel. `run` has two early returns BEFORE
        # `_load_cache` (`if not affected` / `if not factors`, both
        # `return 0, True`). Without this reset, a factor-less run — every
        # factor dropped as degenerate (#780/#2422), so `_last_affected` is
        # NON-empty and `_last_skipped_factors` names them — leaves
        # `_run_ep_version` holding the PREVIOUS run's epoch, i.e. the attribute
        # silently claims "this run saw epoch N" for a run that saw nothing.
        # MEASURED (embedded lane, on the pre-review revision — this line absent
        # AND `_clear_targeted_pass_dirty`'s `iterations` arm absent): after a
        # healthy targeted pass took snapshot 8, a
        # `compute_confidence(factors=[op])` whose only operator was degenerate
        # returned `{converged: True, truncated: False, iterations: 0,
        # diagnostic: factors_skipped}` and swept the untouched claim's
        # `ep_dirty` flag at epoch 8 — the #3139 "a no-op that sweeps its own
        # backlog" false PASS, reachable because the dirty-flag sweep keys on
        # this snapshot. (Reverting THIS line alone no longer reproduces it: the
        # `iterations` arm refuses first. THIS line is pinned by
        # `tests/test_ep_dirty_persist.py`'s
        # `test_a_converged_pass_that_ran_no_factor_clears_nothing` (its
        # `_run_ep_version == -1` assertion); the `iterations` arm is pinned by
        # the `ran-no-factor` row of `test_the_clear_gates_are_fail_closed`.)
        # `-1` is the "no snapshot" sentinel the rest of the class already uses
        # (the constructor sets it, and `_flush_cache`'s guard is explicitly
        # `>= 0` so an unvalidated direct flush stays unconditional).
        self._run_ep_version = -1
        # Run-level evidence is CALL-SCOPED (#330): merge into a local dict so
        # self._evidence is never mutated by run() — otherwise a later run()
        # without evidence would re-apply (and re-write to the graph) stale
        # run-level priors. Constructor evidence still applies every run.
        run_evidence = dict(self._evidence)
        if evidence:
            run_evidence.update(evidence)

        # Cache lifecycle (#330): _node_cache/_msg_cache/_back_cache are a
        # per-run working set. Remove them at entry (before the evidence
        # pre-write and the early returns) so a run that exits early never
        # leaves stale cache behind for public reads (_read_node/_write_node
        # fall through to the graph when the attribute is absent).
        # Epic 903-C4 (#1242): censored-update counter reset per run (the
        # DE2E-6b cost metric — Δ factor updates warm vs from-scratch).
        self._warm_skipped_updates = 0
        for _attr in ("_node_cache", "_msg_cache", "_back_cache"):
            if hasattr(self, _attr):
                delattr(self, _attr)

        # #9275: COLLECT THE AFFECTED SET BEFORE ANY WRITE. This call can refuse
        # the run (`UnaddressableClaimError` — an affected node with no `id`),
        # and a refusal must not leave the evidence pre-write below committed:
        # the pre-write SETs `ep_alpha`/`ep_beta` and (for a non-baseline claim)
        # NULLs `posterior_alpha`/`posterior_beta`, plus their journal records —
        # so with the collection AFTER it, `evidence=` (a public parameter of
        # `run` and of `compute_confidence`) turned "refused, nothing written"
        # into a committed half-write. Nothing in the collection depends on the
        # pre-write (the BFS reads edges, labels and status; the priors are not
        # an input to it), and evidence still applies when there is no affected
        # claim — the pre-write stays ahead of every early return below.
        affected = self._affected_claims(operator_ids, max_hops,
                                         include_draft=include_draft)

        # #9275: ASSEMBLE + GUARD THE FACTORS AHEAD OF THE SAME WRITE. The
        # factor list is the SECOND collection point that can see an id-less
        # claim (Batch 2 collects an operator's inputs verbatim, and the hop
        # admissions NULL-drop such a node, so an operator the selector does not
        # seed still consumes it — see `_affected_claims`' note), and a refusal
        # there must not commit the evidence pre-write below for the same reason
        # the affected set is collected first: `evidence=` is a public parameter,
        # so a refusal that persisted a prior and NULLed a posterior would tell
        # the caller "nothing was written" after writing. Nothing here reads the
        # priors (Batch 1/2/3 read labels, edges, status and `id`), and the
        # pre-write still precedes every early return below, so caller evidence
        # still applies to a run with no affected claim or no factors.
        factors = self._affected_factors(
            affected, include_draft=include_draft,
            skipped=self._last_skipped_factors)
        # The `f[2]` arm is the one that can corrupt a NAMED claim's posterior:
        # an input that names no node is read as `Beta(1, 1)` and votes. The
        # operator-id arm is deliberately NOT here — an id-less OPERATOR yields a
        # factor whose `input_ids` is empty (`WHERE o.id IN $ids` with a NULL
        # operator matches nothing) and `_update_factor` no-ops below two
        # inputs, so such a node cannot change any belief; refusing on it would
        # turn a graph `main` computes (measured: iterations 9, converged, both
        # posteriors stamped) into a refused one.
        # GATED ON WHETHER THE NULL CAN SEND, not on "any flow". (Only a factor
        # that HAS a NULL input can reach this: `_null_input_sends` returns False
        # when there is none, including for an ordinary 3+-input operator.) This
        # is the arm that must be precise: its offender need not be in the run's
        # SCOPE (`_affected_claims`' hops NULL-drop it), so the question is only
        # whether it INFLUENCES a named claim. The affected-set arm asks a
        # different question and stays unconditional: a claim in scope is one the
        # run must ANSWER FOR (hydrated, computed, written back by id). A factor only
        # moves a NAMED claim when the NULL endpoint is a SENDER on an enabled
        # direction (`_update_factor`'s `if fwd:` writes source→target, `if
        # bwd:` target→source; a `-` factor returns before writing anything).
        # So the receive-only shapes are exempt — `-` in full, and a
        # one-directional factor whose NULL sits on the RECEIVING end — while a
        # NULL that sends is refused. MEASURED (2-input direct edge, varying only
        # the direction, named claim's posterior): bidirectional 1.04407021681169,
        # `<-` 1.04407021681169 (the NULL target sends a back-message into the
        # named source), `->` 1.0 and `-` 1.0 (indistinguishable — the named claim
        # is never reached), yet a flat "any flow" gate refused `->` too.
        if any(self._null_input_sends(f) for f in factors):
            # No run set is published: `_last_affected` was reset at entry and is
            # assigned only after this guard. (`_last_skipped_factors` keeps what
            # the assembly just collected — those factors WERE dropped, so the
            # diagnostic describes work that happened.)
            raise self._unaddressable_claim_error("a factor's inputs")

        # Apply evidence priors to graph before EP iterations.
        # ponytail: direct graph write so evidence is visible even
        # when there are no operators / affected claims.
        if run_evidence:
            params_list = [
                {"id": cid, "a": a, "b": b}
                for cid, (a, b) in run_evidence.items()
            ]
            # #7853: id-anchored — sweep the epistemic labels (Point first).
            # Writes are idempotent, so a multi-labelled node written under two
            # labels is harmless.
            for _q in epistemic_label_queries(
                "UNWIND $params AS p "
                "MATCH (n:{label} {id: p.id}) "
                # #852 round-4: mirror _flush_cache's keep_prior semantics —
                # explicit baselines (baseline_set=true) are IMMUTABLE evidence
                # priors; run-level evidence must not clobber them. Also clear
                # any stale posterior so a changed prior is immediately
                # observable (a successful run re-flushes posteriors).
                "SET n.ep_alpha = CASE WHEN coalesce(n.baseline_set,false) "
                "                    THEN n.ep_alpha ELSE p.a END, "
                "    n.ep_beta  = CASE WHEN coalesce(n.baseline_set,false) "
                "                    THEN n.ep_beta  ELSE p.b END, "
                # #852 round-5: clear stale posterior ONLY when the prior
                # actually changed (baseline'd claims keep their posterior —
                # it is the observable EP result and not stale if the prior
                # was rejected). set_point_baseline already clears it on a
                # genuine baseline change.
                "    n.posterior_alpha = CASE WHEN coalesce(n.baseline_set,false) "
                "                           THEN n.posterior_alpha ELSE null END, "
                "    n.posterior_beta  = CASE WHEN coalesce(n.baseline_set,false) "
                "                           THEN n.posterior_beta  ELSE null END, "
                # #11702: clear the `n.confidence` flush-mirror with the
                # posterior it summarises. It is the SERVED belief mean (#2206)
                # and every read/rank surface prefers it, so leaving it behind
                # made a claim report its OLD posterior mean beside its NEW
                # prior — two numbers for one belief on one response. A later
                # flush writes the real value; a baseline'd claim keeps both.
                "    n.confidence = CASE WHEN coalesce(n.baseline_set,false) "
                "                       THEN n.confidence ELSE null END"
            ):
                self._hop_query(
                    _q, {"params": params_list}, hop=None,
                    phase="evidence_prewrite", frontier_size=len(params_list),
                )
            # #2884 D3: this pre-write CLEARS the posterior of every
            # NON-baseline evidence claim (baseline'd claims keep theirs — the
            # CASE above), and it is a committed write whenever the run then
            # early-returns (no affected claims → no flush to overwrite it).
            # Journal the clear, or a rebuild resurrects a posterior the live
            # graph no longer has. Read the non-baseline MATCHed ids rather
            # than reshaping the write statement (the write is unconditional
            # for every matched id). A later flush journals the real
            # posteriors, so replay order restores the final value.
            # SCOPE (honest, #2884 A4): the SAME statement also writes
            # `ep_alpha`/`ep_beta` (conditionally — the CASE keeps an explicit
            # baseline immutable), and the record carries only the posterior
            # clear. The prior is therefore not replayed (same residual as
            # `set_point_baseline`/the inheritance revert — see the note on
            # `set_point_baseline`): journaling it correctly requires the
            # statement's OUTCOME, not its input params.
            if self._emit is not None:
                # #9304: ID-ANCHORED per-label sweep, deduped on the NODE KEY.
                # The shipped form was a single LABEL-FREE disjunction query
                # (`MATCH (n) WHERE (n:Point OR ...) AND n.id IN $ids`) — and a
                # label-free match has no per-`(label, property)` index to
                # anchor on, so it was planned `All Node Scan | (n)` with the
                # id predicate applied per record: cost tracked the GRAPH, on
                # a leg of every confidence pass that carries evidence priors
                # and a wired journal (#6211's defect class). MEASURED
                # (GRAPH.EXPLAIN, this file's fixture): shipped
                # `All Node Scan | (n)`; per-label
                # `Node By Index Scan | (n:{label})`.
                #
                # #7853 is PRESERVED by the dedupe, not by the label-free
                # form: a multi-labelled node (`:Point:Object`, the shape
                # `update_point` PROBES and no production path mints) is matched
                # once per label, so the rows are deduped on `id(n)` — the
                # INTERNAL node
                # id, per `live.EPISTEMIC_ID_KEYS`' rule that a DEDUPE key is
                # `id(n)` and never the coalesced `id` value (a value-collision
                # dedupe already dropped a distinct Event row, #8879) — and it
                # is still journaled exactly ONCE. The sweep is the same
                # `UNWIND` + label-and-id shape as the write above (that one
                # binds `$params AS p`, this one `$ids AS cid`), and `$ids` is
                # the same binding, so it stays inside
                # `test_6211_ep_anchor.py`'s capture filter.
                seen: dict[object, str] = {}
                for _q in epistemic_label_queries(
                    "UNWIND $ids AS cid "
                    "MATCH (n:{label} {id: cid}) "
                    "WHERE coalesce(n.baseline_set, false) = false "
                    "RETURN id(n), n.id"
                ):
                    for _node_id, _claim_id in self._hop_query(
                        _q, {"ids": list(run_evidence)}, hop=None,
                        phase="evidence_prewrite",
                        frontier_size=len(run_evidence),
                    ):
                        seen[_node_id] = _claim_id
                # Sorted, so the journal order is a property of the id set
                # rather than of the engine's row order (every record here is
                # the same posterior clear, so only determinism is at stake).
                #
                # ⛔ #11702: `confidence=None` MUST ride too. The fold is
                # presence-conditional — only the keys a record carries are
                # written — so a record with just the two posterior keys clears
                # the posterior and LEAVES the `n.confidence` mirror the
                # statement above just nulled. Live: the claim reads
                # `absent`/None. Rebuilt from the journal: `baseline`/0.9 — a
                # belief the live graph no longer has, resurrected by recovery.
                # The emit is already filtered to non-baseline claims, which is
                # exactly the predicate the SET uses for the mirror.
                for _cid in sorted(seen.values(), key=str):
                    self._emit("ConfidenceChanged", id=_cid, confidence=None,
                               posterior_alpha=None, posterior_beta=None)

        # #395 (delta C): stash the run set BEFORE the early returns — the
        # write-back callers (sdk.compute_confidence, dream.py) consume
        # _last_affected so the write-back set == the run set by construction,
        # and a vacuous run (empty affected / empty factors) never leaves a
        # previous run's set behind for write-back.
        self._last_affected = affected
        if not affected:
            if not include_draft and operator_ids:
                logger.warning(
                    "EP run seeded with %d id(s) produced no affected claims — "
                    "draft Points/operators are excluded by default (#780); "
                    "pass include_draft=True to include them.",
                    len(operator_ids),
                )
            return 0, True

        # #9275: `factors` (and its id-less refusal) was assembled ABOVE, ahead
        # of the evidence pre-write — do not recompute it here.
        if not factors:
            return 0, True

        # Load once from graph, then run entirely in memory.
        # Only flush final results at the end — eliminates per-iteration I/O.
        self._load_cache(affected)
        self._active_evidence = run_evidence

        # Epic 903-C4 (#1242) — warm-start censoring state: per-factor
        # last-seen input-claim snapshot. Keyed by factor identity (stable
        # across the per-iteration shuffle).
        warm_snapshot: dict[tuple, dict[str, tuple[float, float]]] | None = (
            {} if warm_start else None
        )
        regular_factors, me_factors = self._prepare_factors(factors)

        for iteration in range(self.max_iter):
            # Re-load only on iteration 0 (already loaded above)
            # Subsequent iterations use in-memory cache updated by _write_node/_write_message

            prev = {cid: self._node_cache.get(cid, (1.0, 1.0))
                    for cid in affected}

            random.shuffle(regular_factors)
            for op_id, op_type, input_ids, weight, label, direction in regular_factors:
                if warm_snapshot is not None:
                    # #9275: `key=str` — a hand-written graph can carry an id
                    # that is not a string (a numeric id is addressable and
                    # legitimately runnable), and a mixed-type ordering would
                    # raise here for the same reason it raised in
                    # `sorted(affected)`.
                    key = (op_id, op_type,
                           tuple(sorted(input_ids, key=str)))
                    last = warm_snapshot.get(key)
                    if last is not None:
                        delta = 0.0
                        for cid in input_ids:
                            cur = self._node_cache.get(cid, (1.0, 1.0))
                            old = last.get(cid, cur)
                            delta = max(
                                delta,
                                abs(cur[0] - old[0]) / max(old[0], 1e-6),
                                abs(cur[1] - old[1]) / max(old[1], 1e-6),
                            )
                        if delta <= gamma:
                            # Censored (EFBP): the factor's inputs are
                            # sufficiently unchanged — reuse its previous
                            # message, do not re-update.
                            self._warm_skipped_updates += 1
                            continue
                    self._update_factor(op_id, op_type, input_ids, weight,
                                        label, direction)
                    warm_snapshot[key] = {
                        cid: self._node_cache.get(cid, (1.0, 1.0))
                        for cid in input_ids
                    }
                else:
                    self._update_factor(op_id, op_type, input_ids, weight,
                                        label, direction)
            if me_factors:
                self._update_mutually_exclusive_factors(me_factors, run_evidence)

            for cid in affected:
                self._update_claim_posterior(cid, run_evidence)

            max_change = 0.0
            for cid in affected:
                new_a, new_b = self._node_cache.get(cid, (1.0, 1.0))
                old_a, old_b = prev.get(cid, (1.0, 1.0))
                change = max(
                    abs(new_a - old_a) / max(old_a, 1e-6),
                    abs(new_b - old_b) / max(old_b, 1e-6),
                )
                max_change = max(max_change, change)

            if max_change < self.tol:
                self._flush_cache()
                self._clear_caches()
                return iteration + 1, True

        self._flush_cache()
        self._clear_caches()
        return self.max_iter, False
