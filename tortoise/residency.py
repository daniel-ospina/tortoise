"""The COMPLETENESS MARKER — §17.2, the input §17.3's router reads (#7952).

Postgres is the system of record and FalkorDB is a **derived hot cache**
(``docs/architecture/STORAGE-ARCHITECTURE.md`` §2.0, owner 2026-10-08). A
derived cache is **PARTIAL by design**, and a partial cache cannot tell two
events apart at its own read boundary:

    "the evidence I hold does not answer this"  → escalate a tier (§12.4)
    "this node is not in the cache at all"      → fetch from the record

Collapsed, the second becomes a **NEGATIVE FINDING**: the cache answers ``[]``
and the caller reads *"no such node"*. That is the one wrong answer that is
indistinguishable from a right one — both are ``200`` (§17.2).

This module is that marker's ONE home. It answers ONE question at the read
boundary: **could the store this read consulted SEE the answer?**

* ``hot``      — the store's declared coverage includes this read, so an empty
                 answer IS a finding of absence *within that store*.
* ``not-hot``  — the read falls outside the **known-hot set**. The store cannot
                 see it; the answer must be fetched from the record. It is a
                 **miss on residency**, never *"no such node"*.

⛔ **NOT A FIFTH STATUS TERM** (§17.3). The recorded read-status vocabulary is
``available | empty | degraded | unconfigured`` — four terms, ONE home,
``tortoise/status_vocabulary.py``, whose own text forbids a fifth. ``not-hot``
is a **directive about where to look**, not a status of the read: it says
*"ask the record"*, and the record's answer is what a status names. So it is
carried in its OWN field (``residency``, the ``response_fields`` pattern the
status field itself uses — #3863) and is never minted as a term.

The load-bearing consequence, stated against the code that could break it
(§17.3): under a PARTIAL declaration **``hits == 0`` alone no longer
establishes ``empty``**. A zero-hit read of a partially-covered store is a
residency miss, and when the truth fetch could not be made the read is
**``degraded``** — never ``empty``. ``apply_residency`` below is that rule, in
one place.

**The declaration (the known-hot set) is DATA — declared, never implicit**
(interface B / §2.2). This module reads it from the graph's own keyed-``:Meta``
idiom (the ``config_reset`` precedent), fail-safe: a missing, malformed or
unreadable declaration is ``complete`` — the §2.0 default while the FalkorDB
limit is held high, under which the marker CANNOT fire. ⚠️ That is *deferred,
not absent* (§17.3), and this ``:Meta`` node is the marker's interim home; the
control-plane residency metadata named on #7879 §2.6 and the cache projection
(#7971) own the authoritative declaration and replace the reader here — they
must not re-implement the classifier.

⛔ The marker is OFF BY DEFAULT. ``residency_enabled()`` reads
``TORTOISE_RESIDENCY`` (the #4097 truthy contract); unset or ``0`` leaves every
response byte-identical, and the read path never issues the declaration query
at all.

⚠️ ONE EXCEPTION, and it is the RECORD-SERVE seam's, not this flag's (#12941).
When ``TORTOISE_RECORD_SERVE`` is ARMED, an empty read the truth store could not
answer carries ``residency: "not-hot"`` — emitted by
``record_serve.ServedAnswer.absent_wire`` and the SDK's
``get_point(served_out=…)`` WITHOUT reading this flag, because there the verdict
is not this marker's guess about a partial store: it is a fact about which store
was asked, and ``record_serve.RECORD_ANSWERED_REASONS`` is what separates it from
an established absence. That is #7952's load-bearing rule — *a cache miss must
say ``not-hot``, never return empty* — and gating it on a SECOND flag would make
an armed deployment report a false absence whenever an operator armed one switch
and not the other. So the sentence above is exactly true of this module's own
emission path (the search read: ``mark_residency`` / ``read_declaration``) and is
not a claim about the record-serve seam.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from uuid import uuid4

from .env_truthy import is_truthy

#: The two verdicts. ``not-hot`` is spelled exactly as §17.2/§17.3 record it.
RESIDENCY_HOT = "hot"
RESIDENCY_NOT_HOT = "not-hot"
RESIDENCY_VERDICTS: tuple[str, ...] = (RESIDENCY_HOT, RESIDENCY_NOT_HOT)

#: The REPAIR's verdict — a THIRD residency value, and deliberately NOT a third
#: member of :data:`RESIDENCY_VERDICTS` (#13103).
#:
#: The pair above answers ONE two-valued question at the read boundary: *could the
#: store this read consulted SEE the answer?* ``hot`` / ``not-hot`` is total over
#: that question, and every reader of it (``residency_router``'s marker validation,
#: ``apply_residency``'s ``not-hot`` ⇒ not-``empty`` rule) acts on the pair, so a
#: third member would make a binary switch tri-state for no reader's benefit.
#:
#: ``faulted-in`` answers a LATER question that only exists once the record has
#: been consulted: *the answer was outside the window, and here it is, from the
#: record.* It is the state §9.1's route 3 requires — *"every demoted answer is
#: labelled with a reason and repaired from the record"* — and it is the
#: customer-visible half of the fault-in path (``#13103``): an answer whose
#: canonical is not resident is **not an error and not a miss**; it is a complete
#: answer served from the source of truth, and the caller is entitled to know it
#: did not come from the fast tier so it can weigh a repeated one as IOPS rather
#: than a surprise.
#:
#: ⛔ It is NOT ``degraded``. ``degraded`` is the recorded term for an IMPAIRED
#: memory (``status_vocabulary``: the store is configured but could not be
#: reached). Nothing here is impaired: two stores answered, and the authoritative
#: one answered completely. Reporting a faulted-in hit as ``degraded`` would
#: relabel every cold-tier read as an outage — the same misattribution
#: ``record_serve.FALLBACK_RECORD_BOUND_MISS`` exists to prevent one seam over.
#:
#: It rides the SAME ``residency`` field (``RESIDENCY_FIELD``), because it is a
#: statement about residency and about nothing else — an answer that came from
#: outside the window. Its reason string is declared in the set the record door
#: already governs (``record_serve.FALLBACK_NOT_RESIDENT``), where it is COUNTED,
#: so the rate is measurable rather than asserted.
RESIDENCY_FAULTED_IN = "faulted-in"

#: The declaration's two coverage states — the KNOWN-HOT SET's shape.
COVERAGE_COMPLETE = "complete"   # the store holds everything; the marker cannot fire
COVERAGE_PARTIAL = "partial"     # the store holds a declared subset
COVERAGE_STATES: tuple[str, ...] = (COVERAGE_COMPLETE, COVERAGE_PARTIAL)

#: The response field the marker rides. Its own field, never a status term.
RESIDENCY_FIELD = "residency"

#: The env flag that turns the field on (the #4097 truthy contract).
RESIDENCY_FLAG_ENV = "TORTOISE_RESIDENCY"

#: The keyed ``:Meta`` node the interim declaration lives on.
DECLARATION_META_KEY = "residency"

#: The two EP truncation-boundary degradation REASON strings (§7 "label what
#: was truncated"). They attach to the recorded ``degraded`` term as a reason
#: field — they are NOT a fifth status term (§17.3; ``status_vocabulary`` is
#: untouched).
DEGRADED_TRUNCATED_BOUNDARY = "truncated_boundary"
DEGRADED_INSUFFICIENT_GRAPH = "insufficient_graph"
EP_BOUNDARY_DEGRADATIONS: tuple[str, ...] = (
    DEGRADED_TRUNCATED_BOUNDARY,
    DEGRADED_INSUFFICIENT_GRAPH,
)

#: A confidence within this many EP hops of a truncated boundary is refused.
#: Beyond it the confidence may be returned, annotated degraded.
EP_BOUNDARY_REFUSAL_HOPS = 2


def residency_enabled() -> bool:
    """May the read surface EMIT the marker? (default off — #4097 truthy set)

    Off means the read path never reads a declaration and the response carries
    no ``residency`` key, so a default deployment is byte-identical.
    """
    return is_truthy(os.environ.get(RESIDENCY_FLAG_ENV))


@dataclass(frozen=True)
class ResidencyDeclaration:
    """The KNOWN-HOT SET, declared — interface B / §2.2.

    ``coverage``  ``complete`` (the default) or ``partial``.
    ``hot_keys``  for a ``partial`` declaration, the enumerated keys the store
                  claims to cover. ``None`` (an unenumerated partial store)
                  claims NO key: a node lookup that misses is a residency miss,
                  because nothing states the store ever held it.
    ``source``    provenance — where the declaration was read. ``None`` means
                  no declaration was found; a human-readable string names the
                  unreadable/malformed case so an operator can see WHY the
                  marker stayed quiet rather than assume coverage.
    """

    coverage: str = COVERAGE_COMPLETE
    hot_keys: frozenset[str] | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        if self.coverage not in COVERAGE_STATES:
            raise ValueError(
                f"coverage must be one of {COVERAGE_STATES}, got "
                f"{self.coverage!r}")

    @property
    def partial(self) -> bool:
        return self.coverage == COVERAGE_PARTIAL

    def covers(self, key: str | None) -> bool:
        """Does the declared hot set include ``key``?

        A COMPLETE declaration covers everything (the cache is the whole
        graph). A PARTIAL declaration covers exactly the keys it ENUMERATES —
        an unenumerated partial store covers nothing, because *"we hold a
        subset"* is not a claim about any particular node.
        """
        if not self.partial:
            return True
        if key is None:
            return False
        return bool(self.hot_keys) and key in self.hot_keys


def mark_residency(declaration: ResidencyDeclaration, *,
                   hits: int, key: str | None = None) -> str:
    """The completeness marker for ONE read — ``hot`` or ``not-hot``.

    ``hits``  rows the read returned. ``> 0`` proves the store could see
              something the caller asked for, whatever the declaration says.
    ``key``   the node the read named, when it named one — the only case in
              which a declaration can separate *"outside the hot set"* from
              *"inside it and genuinely absent"*.

    The polarity is deliberate and must not be softened: a PARTIAL declaration
    turns a zero-hit read into ``not-hot`` UNLESS the read named a key the
    declaration covers. An empty result is never allowed to stand in for the
    marker — that is the whole defect §17.2 records.
    """
    if not declaration.partial:
        return RESIDENCY_HOT
    if hits > 0:
        # Something the caller asked for came back, so the store could see.
        return RESIDENCY_HOT
    if key is not None and declaration.covers(key):
        # Inside the known-hot set: a miss here IS a finding of absence within
        # the store, so `empty` (a status) can stand on its own.
        return RESIDENCY_HOT
    return RESIDENCY_NOT_HOT


def ep_boundary_degradation(
    declaration: ResidencyDeclaration | None,
    *,
    min_truncation_hop: int | None = None,
) -> str | None:
    """Classify an EP confidence read against a partial-residency declaration.

    Returns ``None`` on a complete (or absent) declaration — the graph holds
    everything, so no truncation boundary exists. Under a ``partial``
    declaration, a target claim or dependency within
    :data:`EP_BOUNDARY_REFUSAL_HOPS` hops of the boundary is
    :data:`DEGRADED_INSUFFICIENT_GRAPH` (the resident graph cannot support the
    claim); a distant boundary (``min_truncation_hop > 2``) or unspecified
    partial coverage (``None``) is :data:`DEGRADED_TRUNCATED_BOUNDARY`.
    """
    if declaration is None:
        return None
    if getattr(declaration, "coverage", None) != COVERAGE_PARTIAL:
        return None
    if (min_truncation_hop is not None
            and min_truncation_hop <= EP_BOUNDARY_REFUSAL_HOPS):
        return DEGRADED_INSUFFICIENT_GRAPH
    return DEGRADED_TRUNCATED_BOUNDARY


def apply_residency(status: str | None, marker: str | None, *,
                    record_consulted: bool = False) -> str | None:
    """Fold the marker into the recorded status — §17.3's consequence, once.

    The four recorded terms keep naming what they name. The ONE change is the
    load-bearing one: a **``not-hot`` read may not be reported as ``empty``**.
    ``empty`` means *"the store was reached and held nothing"*, which a partial
    cache cannot establish. When the truth store was consulted and held nothing
    the read IS ``empty``; when it could not be consulted the read is impaired
    — ``degraded``, the recorded term for an impaired memory.

    Nothing else moves: ``available`` / ``degraded`` / ``unconfigured`` pass
    through untouched (a marker never upgrades a read, and never downgrades a
    store that failed to answer).
    """
    from .status_vocabulary import (
        STATUS_DEGRADED,
        STATUS_EMPTY,
    )

    if marker != RESIDENCY_NOT_HOT:
        return status
    if status != STATUS_EMPTY:
        return status
    if record_consulted:
        return status
    return STATUS_DEGRADED


def combine_residency(*markers: str | None) -> str | None:
    """Coalesce the markers of the legs that make up ONE composite read.

    A composite is a residency miss when ANY leg fell outside the known-hot
    set: the answer the caller receives is then incomplete, and the directive
    is *"ask the record"* either way. ``None`` when no leg was assessed — the
    caller asked for no marker, so the field stays absent rather than being
    filled with a verdict nothing measured.
    """
    present = [m for m in markers if m is not None]
    if not present:
        return None
    if RESIDENCY_NOT_HOT in present:
        return RESIDENCY_NOT_HOT
    return RESIDENCY_HOT


def combine_alternative_residency(*markers: str | None) -> str | None:
    """Coalesce the markers of legs that are ALTERNATIVE addresses of ONE node.

    ⛔ NOT `combine_residency`, and the difference is the question the legs
    answer. That function coalesces the PARTS OF ONE ANSWER (a text leg and a
    relation leg): if any part fell outside the known-hot set, the answer is
    incomplete, so the composite is ``not-hot``. Here the legs are the SAME node
    under DIFFERENT LABELS — a bare id does not say which label holds it, so the
    door asks each — and at most ONE of them can be hot, because a projection
    writes one row per node (``Point:<id>`` and ``Object:<id>`` are never both
    covered).

    The composite rule applied to ALTERNATIVE labels therefore reads ``not-hot``
    on ANY ``partial`` declaration, including for a seed the declaration
    genuinely covers: every read then faults in from the record for a node the
    marker says the cache holds. That direction is fail-safe (extra record IOPS,
    never a wrong node) but it is not what the marker means, and the per-key
    marker it was handed buys nothing. So a seed is hot when ANY label's key is
    inside the declared hot set: the cache could see the node under that label,
    and a miss is then a finding of absence within the store (§17.2).

    ``None`` when no leg was assessed, exactly as the composite rule does.
    """
    present = [m for m in markers if m is not None]
    if not present:
        return None
    if RESIDENCY_HOT in present:
        return RESIDENCY_HOT
    return RESIDENCY_NOT_HOT


# ── the declaration's reader (the interim `:Meta` home) ─────────────────────


def _parse_hot_keys(raw: object) -> frozenset[str] | None:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return None
    keys = frozenset(k for k in raw if isinstance(k, str))
    return keys or None


def read_declaration(g, *, timeout_ms: int = 500) -> ResidencyDeclaration:
    """Read the known-hot set from the graph's keyed ``:Meta`` marker.

    Fail-safe by design: the marker's failure direction is to stay QUIET, never
    to fire falsely. A missing declaration (the normal state — §2.0 keeps the
    FalkorDB limit high so the cache is complete), a malformed one (an
    unparseable ``coverage``), or a query that raises all return ``complete``,
    with ``source`` naming what happened so the state is visible rather than
    assumed. A bound is applied so a wedged store cannot stall the read the
    marker annotates.
    """
    try:
        rows = g.query(
            "MATCH (n:Meta {key:$key}) RETURN n.coverage, n.hot_keys",
            params={"key": DECLARATION_META_KEY},
            timeout=int(timeout_ms),
        ).result_set
    except Exception as e:
        return ResidencyDeclaration(source=f"unreadable:{type(e).__name__}")
    if not rows:
        return ResidencyDeclaration(source=None)
    row = rows[0]
    coverage = row[0] if len(row) > 0 else None
    hot_keys = _parse_hot_keys(row[1]) if len(row) > 1 else None
    if coverage not in COVERAGE_STATES:
        return ResidencyDeclaration(
            source=f"malformed:{coverage!r}")
    return ResidencyDeclaration(
        coverage=coverage,
        hot_keys=hot_keys,
        source=f"meta:{DECLARATION_META_KEY}",
    )


def declare_residency(g, declaration: ResidencyDeclaration) -> None:
    """Write the known-hot set onto the graph's ``:Meta`` marker.

    The declaration is graph-local operator metadata (the ``config_reset``
    precedent — a keyed ``:Meta`` node), not an ontology write: it carries no
    ``Point``, no edge and no EP weight. ⚠️ Interim home: the cache projection
    (#7971) and the control-plane residency metadata (§2.6) replace it, and
    they should keep using this writer so the format has ONE declaration.
    """
    # Even re-declaring the same subset invalidates an in-flight refill check.
    props: dict[str, object] = {"coverage": declaration.coverage,
                                "residency_revision": uuid4().hex}
    # ALWAYS write the enumeration. ``SET n += $props`` is an ADDITIVE merge, so
    # omitting ``hot_keys`` for an unenumerated declaration would leave the
    # PREVIOUS enumeration on the node: a stale known-hot set the reader would
    # then report as coverage this declaration no longer claims (§17.2 — the
    # "empty is not a finding" defect the marker exists to prevent). ``[]``
    # reads back as ``None`` ("claims NO key") via ``_parse_hot_keys``, so the
    # write is a full REPLACE, not a merge.
    props["hot_keys"] = sorted(declaration.hot_keys or [])
    # Repeated evictions revise the marker but do not start a new period
    # of partial coverage. A completed refill ends all prior skip exemptions.
    g.query(
        "MERGE (n:Meta {key:$key}) "
        "SET n.partial_since = CASE WHEN n.coverage = 'partial' "
        "THEN coalesce(n.partial_since, $revision) ELSE $revision END "
        "SET n += $props",
        params={"key": DECLARATION_META_KEY, "props": props,
                "revision": props["residency_revision"]},
    )


@dataclass(frozen=True)
class ResidencySnapshot:
    node_id: int
    revision: str | None
    declaration: ResidencyDeclaration
    # Preserve order and null vs [] for comparison with pre-revision writers.
    raw_keys: tuple[str, ...] | None


def residency_snapshot(g, *, timeout_ms: int) -> ResidencySnapshot | None:
    """Count and inspect in a single row even when the server caps result sets."""
    rows = g.ro_query(
        "MATCH (m:Meta {key:$key}) WITH collect(m) AS markers "
        "WITH size(markers) AS total, markers[0] AS n "
        "RETURN total, id(n), n.residency_revision, n.coverage, n.hot_keys",
        params={"key": DECLARATION_META_KEY}, timeout=timeout_ms,
    ).result_set
    [(total, node_id, revision, coverage, keys)] = rows
    if type(total) is not int:
        raise ValueError("invalid marker count")
    if total == 0:
        return None
    if total != 1 or type(node_id) is not int:
        raise ValueError("ambiguous residency marker")
    if revision is not None and (not isinstance(revision, str) or not revision.strip()):
        raise ValueError("invalid residency revision")
    if keys is not None and (not isinstance(keys, list)
                             or not all(isinstance(k, str) for k in keys)):
        raise ValueError("invalid residency hot keys")
    return ResidencySnapshot(node_id, revision, ResidencyDeclaration(
        coverage=coverage, hot_keys=_parse_hot_keys(keys),
        source=f"meta:{DECLARATION_META_KEY}"), None if keys is None else tuple(keys))


def clear_residency(g, *, expected: ResidencySnapshot | None = None,
                    timeout_ms: int = 2000) -> bool:
    """Remove a declaration, or conditionally mark a verified refill complete.

    Keep an explicit marker for recovery. Readers that require positive proof
    of coverage cannot distinguish deletion from a never-declared graph.
    """
    if expected is not None:
        from tortoise.projection import _graph_metadata_write_scope

        if not expected.declaration.partial:
            raise ValueError("expected a partial declaration")
        revision = uuid4().hex
        revision_match = ("n.residency_revision IS NULL" if expected.revision is None
                          else "n.residency_revision=$old")
        keys_match = ("n.hot_keys IS NULL" if expected.raw_keys is None
                      else "n.hot_keys=$keys")
        # No corpus event describes this graph-local marker. Rebuilds preserve
        # it, so only the declaration observed before verification may change.
        with _graph_metadata_write_scope("verified residency recovery"):
            changed = g.query(
                "MATCH (m:Meta {key:$key}) WITH collect(m) AS markers "
                "WHERE size(markers)=1 WITH markers[0] AS n "
                "WHERE id(n)=$node AND n.coverage='partial' "
                f"AND {revision_match} AND {keys_match} "
                "SET n.coverage='complete', n.hot_keys=[], n.residency_revision=$new "
                "RETURN id(n)",
                params={"key": DECLARATION_META_KEY, "node": expected.node_id,
                        "old": expected.revision or "", "new": revision,
                        "keys": list(expected.raw_keys or ())},
                timeout=timeout_ms,
            ).result_set
        if changed != [[expected.node_id]]:
            raise ValueError("residency declaration changed")
        after = residency_snapshot(g, timeout_ms=timeout_ms)
        if after != ResidencySnapshot(expected.node_id, revision, ResidencyDeclaration(
                coverage=COVERAGE_COMPLETE, source=f"meta:{DECLARATION_META_KEY}"), ()):
            raise ValueError("residency readback failed")
        return True

    rows = g.query(
        "MATCH (n:Meta {key:$key}) RETURN 1",
        params={"key": DECLARATION_META_KEY},
    ).result_set
    if not rows:
        return False
    g.query(
        "MATCH (n:Meta {key:$key}) DETACH DELETE n",
        params={"key": DECLARATION_META_KEY},
    )
    return True
