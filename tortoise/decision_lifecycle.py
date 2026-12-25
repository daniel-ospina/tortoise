"""#15147 — the DECISION's own read rules, in one place.

A decision is an ``:Event`` with a lifecycle (``docs/plans/2026-12-03-decision-process-and-options.md``
§1). Its state is decided by TWO fields — ``endedAt`` and the
``status`` word — and the word alone cannot answer the two questions a reader
actually has:

* **is it finished?** — ``endedAt`` is set. (A ``live`` decision may be open OR
  concluded, so the word gets this wrong.)
* **did it conclude?** — ``endedAt`` is set **and** it carries at least one
  ``selectedIn`` edge. Choosing nothing is zero edges, not a sentinel.

⛔ The predicates themselves live in :mod:`tortoise.lifecycle_vocabulary` — the
ONE write door for the vocabulary, which also owns the state table. This module
adds only the Cypher *reads*, so there is no second spelling of the rule: every
function here filters through those predicates rather than re-typing them in a
WHERE clause.

Why the reads exist at all, and what they are NOT:

* They are **internal readers**, not a served tool. #15147 S2 changes no MCP or
  SDK surface (S6/S7/S9 are separately gated on the owner's approval).
* **Hiding is a call option, never a field** (lifecycle model §2, note §8.8). The
  by-name Event read returns an ended decision UNCONDITIONALLY; retrieval legs may
  exclude ended records only when the caller asked for current ones
  (``search_engine._STATUS_FILTERED_LABELS`` + the ``include_terminal`` /
  ``excluded_statuses=()`` opt-in). Nothing here drops a row by default.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .lifecycle_vocabulary import (
    DECISION_EVENT_KIND,
    DECISION_OUTCOME_NONE,
    is_decision_concluded,
    is_decision_finished,
    names_a_decision,
)

__all__ = [
    "DECISION_EVENT_KIND",
    "DECISION_OUTCOME_NONE",
    "concluded_decisions",
    "decision_participation_counts",
    "finished_decisions",
    "is_decision_concluded",
    "is_decision_finished",
    "stored_event_lifecycle",
]

#: The KIND half of the read — a SUPERSET prefilter, never the rule itself.
#:
#: ⛔ THE RULE LIVES IN ONE PLACE AND IT IS PYTHON:
#: :func:`~tortoise.lifecycle_vocabulary.names_a_decision`. Every earlier version
#: of this constant was a Cypher MIRROR of that predicate, and a mirror drifts —
#: twice, in one change (#15179 review P2 then F3):
#:
#:   * namespaces — an Event written with ``eventKind='core:decision'`` was
#:     table-ENFORCED at the write door and ABSENT from both reads below;
#:   * whitespace — Cypher's ``trim()`` removes SPACES while ``.strip()`` removes
#:     every character Python calls whitespace (**29** of them: the ASCII control
#:     set, ``0x1c``-``0x1f``, ``0x85``, ``0xa0``, ``0x1680``, the ``0x2000``-
#:     ``0x200a`` spaces, ``0x2028``/``0x2029``, ``0x202f``, ``0x205f``,
#:     ``0x3000``), so a ``\u2003``- or ``\xa0``-padded decision was enforced at
#:     the door and invisible to the reads.
#:
#: The mirror was not fixable, which is why it is gone rather than widened: the
#: only Cypher that reproduces ``.strip()`` over that set is a 28-deep
#: ``replace()`` chain, and FalkorDB TIMES OUT on it (measured, per-query). So the
#: reads filter in Python, and this constant only narrows the scan to a set that
#: cannot exclude a row the predicate ACCEPTS — every accepted spelling contains
#: the contiguous core ``decision`` (padding sits at the edges, a namespace adds
#: a prefix), so ``CONTAINS`` is a superset. It over-selects (``decision_x``)
#: exactly where the Python filter then rejects.
#:
#: Consequently ``_decision_rows`` applies ``limit`` AFTER filtering: a Cypher
#: ``LIMIT`` would cap the SUPERSET and under-return real decisions. The bound is
#: the kind-prefiltered population, not the graph.
_KIND_PREFILTER = (
    f"toLower(coalesce(e.eventKind, '')) CONTAINS '{DECISION_EVENT_KIND}'")

#: The decision half of the read, as ONE Cypher predicate pair.
#:
#: ⛔ ``endedAt`` is absent-or-``null`` in a graph that has never carried it, and
#: an empty string is the projection's other "absent" spelling
#: (``_upsert_event`` writes ``inner.get("startedAt", "")``). ``coalesce(…, '')``
#: collapses both, so the finished test matches :func:`is_decision_finished`
#: exactly — a second spelling of the rule is how the two answers diverge.
_FINISHED = "coalesce(e.endedAt, '') <> ''"
#: ⛔ Concluded is a JOIN, not a property test: since #15195 a decision's
#: selection is its `selectedIn` EDGES, so "did it choose?" is "does such an edge
#: exist" — which this backend answers with a MATCH join (`concluded_decisions`),
#: not with a `WHERE` predicate. (FalkorDB rejects `EXISTS { }`, measured.)


def _decision_rows(graph, predicate: str, limit: int) -> list[dict]:
    """Recent decision Events matching ``predicate``, newest first."""
    if not isinstance(limit, int) or limit <= 0:
        return []
    rows = graph.ro_query(
        "MATCH (e:Event) "
        f"WHERE ({_KIND_PREFILTER}) "
        f"  AND ({predicate}) "
        "RETURN properties(e) ORDER BY e.startedAt DESC",
    ).result_set
    # ⛔ THE KIND TEST IS `names_a_decision`, NOT A PREDICATE — see
    # `_KIND_PREFILTER`: one implementation of the rule (namespaces, case,
    # padding) so no read can answer differently from the write door.
    kept = [row[0] for row in rows
            if names_a_decision(row[0].get("eventKind"))]
    return kept[:limit]


#: The STORED half of the decision state table, as ONE read (#15147 S3).
#:
#: ⛔ ``status`` IS PART OF THE READ. A door that merges a delta over
#: ``endedAt`` alone makes the table see ``word=None`` on a node that HAS a word,
#: and refuses the most natural conclude payload with a diagnosis that is simply
#: false. Measured at #15179's review: ``update_knowledge(decision,
#: endedAt=...)`` on a worded decision was REFUSED as "declares `endedAt` but no
#: lifecycle word" — over-block with a wrong diagnosis, on a row the table
#: accepts.
#:
#: ⛔ BOTH identity keys, matching ``sdk._update_entity``'s reachability probe
#: (``e.eventId = $id OR e.id = $id``): a ``:Point:Event`` hybrid carries its
#: identity on ``id``, and the doors must not disagree about which nodes are
#: Events — that disagreement is the #3311 / review-cycle-10 class, one field over.
#:
#: A ``count(e)`` aggregate, so the read answers exactly one row for a miss as
#: well as for a hit (an empty ``result_set`` is not the miss signal here).
_STORED_LIFECYCLE = (
    "MATCH (e:Event) WHERE e.eventId = $id OR e.id = $id "
    "RETURN count(e), head(collect(e.endedAt)), "
    "       head(collect(e.eventKind)), head(collect(e.status))")


def stored_event_lifecycle(graph, event_id: object) -> dict | None:
    """The target ``:Event``'s current ``(endedAt, eventKind, status)``.

    ⛔ No ``outcome``: since #15195 a decision's selection is its ``selectedIn``
    edges (see :func:`selected_count`), so this read answers only the lifecycle
    fields the state table judges.

    The STORED half of the table: the writer applies ``SET n += $props``, so the
    row the table must judge is ``props`` OVER this, and
    :func:`tortoise.live.refuse_event_lifecycle_state` performs exactly that merge.

    ``None`` when there is nothing to merge — no graph, a non-``str`` id (the fold
    refuses anything else: ``if not isinstance(rid, str): return 0``), or no node
    under either identity key. The door then judges the declared values alone,
    which is the narrower and correct answer there.

    ⛔ ONE read for every door that has to answer this (the two state-op arms and
    ``sdk._update_entity``), so no door can drift on which fields ``stored``
    carries — the defect that made the word-less delta above a false refusal was
    precisely one door spelling its own read.

    I/O failures PROPAGATE. An unreadable handle is an outage, not a caller's bug,
    and a door that treats it as "no node" would silently skip the table; the
    caller decides its own posture (``_emit`` lets it abort before its commit
    point, ``EventAPI.emit_belief`` degrades at its eager arm and lets ``_emit``
    re-read at the commit point).
    """
    if graph is None or not isinstance(event_id, str):
        return None
    row = graph.ro_query(_STORED_LIFECYCLE,
                      params={"id": event_id}).result_set[0]
    if not row[0]:
        return None
    return {"endedAt": row[1], "eventKind": row[2], "status": row[3]}


_DECISION_PIN_ARMS: frozenset[tuple[str, str]] = frozenset({
    ("Event", "id"),
    ("Event", "eventId"),
    ("Event", "url"),
    ("Point", "id"),
    ("Point", "url"),
    ("Point", "eventId"),
    ("Object", "id"),
    ("Object", "url"),
    ("Object", "eventId"),
    ("Subject", "id"),
    ("Subject", "url"),
    ("Subject", "eventId"),
    ("Source", "id"),
    ("Source", "url"),
})


_MAX_FALKOR_GID: int = (1 << 63) - 1


def decision_participation_counts(
    graph,
    decision_ids: Iterable[object],
    *,
    admit: Callable[[str], bool] | None = None,
    decision_pins: dict[str, tuple] | None = None,
) -> dict[str, dict[str, int]]:
    """Batch selected/option counts per decision — ONE read for every door.

    ⛔ ONE read for every door that has to answer "how many options did this
    decision SELECT / consider" (#15195, extended to the batch door in #16579's
    review P3), for the reason :func:`stored_event_lifecycle` states: a door
    that spells its own count is a second spelling of the rule. Both
    :func:`selected_count` and ``sense_making.list_sense_making_decisions``
    read through here, so the two cannot drift.

    Returns ``{decision_id: {"selected_count": int, "option_count": int}}`` for
    each requested id (an unknown id reads 0/0). ``admit`` is an optional
    node-visibility predicate — the core-neutral seam the sense-making doors
    receive as a ``ReadVisibilityPolicy`` — and a node without an identity
    (``coalesce(id, eventId, url)``) is never counted, because no door can
    admit or address it.
    """
    ids = list(dict.fromkeys(
        d for d in decision_ids if isinstance(d, str) and d
    ))
    if graph is None or not ids:
        return {}
    pinned_by_arm: dict[tuple[str, str], list[dict[str, object]]] = {}
    unpinned_ids: list[str] = []
    if decision_pins:
        for did in ids:
            if did not in decision_pins:
                unpinned_ids.append(did)
                continue
            pin = decision_pins[did]
            if (
                isinstance(pin, tuple)
                and len(pin) in (2, 3)
                and isinstance(pin[0], tuple)
                and len(pin[0]) == 2
                and isinstance(pin[0][0], str)
                and isinstance(pin[0][1], str)
                and pin[0] in _DECISION_PIN_ARMS
                and isinstance(pin[1], int)
                and not isinstance(pin[1], bool)
                and 0 <= pin[1] <= _MAX_FALKOR_GID
            ):
                lookup = did if len(pin) == 2 else pin[2]
                if isinstance(lookup, str) and lookup:
                    pinned_by_arm.setdefault(pin[0], []).append(
                        {"pid": did, "lookup": lookup, "gid": pin[1]}
                    )
            # Explicitly supplied pins that fail validation stay excluded
            # instead of falling back to unpinned lookup where a colliding
            # Event could answer.
    else:
        unpinned_ids = ids

    wanted = set(ids)
    buckets: dict[str, dict[str, set[str]]] = {}
    for (label, prop), pairs in pinned_by_arm.items():
        prows = graph.ro_query(
            "UNWIND $pairs AS pair "
            f"MATCH (e:{label} {{{prop}: pair.lookup}}) "
            "WHERE id(e) = pair.gid AND e:Event "
            "AND coalesce(e.is_operator, false) = false AND e.op_type IS NULL "
            "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
            "AND (pair.pid = pair.lookup OR CASE "
            "  WHEN coalesce(e.id, '') <> '' THEN e.id "
            "  WHEN coalesce(e.eventId, '') <> '' THEN e.eventId "
            "  ELSE e.url END = pair.pid) "
            "OPTIONAL MATCH (opt)-[r:consideredIn|selectedIn]->(e) "
            "WHERE coalesce(opt.is_operator, false) = false AND opt.op_type IS NULL "
            "AND NOT opt:Concept AND NOT opt:ConceptScheme AND NOT opt:Tag AND NOT opt:GraphEvent "
            "RETURN pair.pid AS did, type(r) AS rtype, opt.id, opt.eventId, opt.url",
            params={"pairs": pairs},
        ).result_set
        for did, rtype, opt_id, opt_evid, opt_url in prows:
            if not isinstance(did, str) or did not in wanted:
                continue
            bucket = buckets.setdefault(did, {"selected": set(), "option": set()})
            oid = next(
                (v for v in (opt_id, opt_evid, opt_url) if isinstance(v, str) and v),
                None,
            )
            if oid is None:
                continue
            if admit is not None and not admit(oid):
                continue
            bucket["option"].add(oid)
            if rtype == "selectedIn":
                bucket["selected"].add(oid)

    if unpinned_ids:
        rows = graph.ro_query(
            "MATCH (e:Event) WHERE (e.eventId IN $ids OR e.id IN $ids) "
            "AND coalesce(e.is_operator, false) = false AND e.op_type IS NULL "
            "AND NOT e:Concept AND NOT e:ConceptScheme AND NOT e:Tag AND NOT e:GraphEvent "
            "OPTIONAL MATCH (opt)-[r:consideredIn|selectedIn]->(e) "
            "WHERE coalesce(opt.is_operator, false) = false AND opt.op_type IS NULL "
            "AND NOT opt:Concept AND NOT opt:ConceptScheme AND NOT opt:Tag AND NOT opt:GraphEvent "
            "RETURN e.eventId AS evid, e.id AS eid, type(r) AS rtype, "
            "       opt.id, opt.eventId, opt.url",
            params={"ids": unpinned_ids},
        ).result_set
        unpinned_wanted = set(unpinned_ids)
        for evid, eid, rtype, opt_id, opt_evid, opt_url in rows:
            for did in (evid, eid):
                if not isinstance(did, str) or did not in unpinned_wanted:
                    continue
                bucket = buckets.setdefault(did, {"selected": set(), "option": set()})
                oid = next(
                    (v for v in (opt_id, opt_evid, opt_url) if isinstance(v, str) and v),
                    None,
                )
                if oid is None:
                    continue
                if admit is not None and not admit(oid):
                    continue
                bucket["option"].add(oid)
                if rtype == "selectedIn":
                    bucket["selected"].add(oid)
    out: dict[str, dict[str, int]] = {}
    for did in ids:
        bucket = buckets.get(did)
        out[did] = {
            "selected_count": len(bucket["selected"]) if bucket else 0,
            "option_count": len(bucket["option"]) if bucket else 0,
        }
    return out


def selected_count(graph, decision_id: object) -> int:
    """How many options this decision SELECTED (#15195).

    ⛔ ONE read for every door that has to answer it, for the reason
    :func:`stored_event_lifecycle` states: a door that spells its own count is a
    second spelling of the rule. The state table cannot see edges, so the rule
    "a decision that already chose cannot be called off" needs this number passed
    INTO the door (``refuse_event_lifecycle_state(selected_count=...)``) — an
    ended-with-selection record cannot become ``deprecated`` without retracting
    the selection first, which is the reopen path.

    Delegates to :func:`decision_participation_counts` — the ONE spelling.
    """
    if graph is None or not isinstance(decision_id, str):
        return 0
    try:
        return decision_participation_counts(graph, [decision_id]).get(
            decision_id, {}
        ).get("selected_count", 0)
    except (TypeError, ValueError):
        return 0


def concluded_decisions(graph, *, limit: int = 50) -> list[dict]:
    """Every decision that SELECTED something — note §8.5's read.

    "We decided something." Under ``docs/ONTOLOGY.md`` §4.5's 3-axis model
    (extent, record status, selection), returns R iff ``endedAt`` is set **and**
    R carries at least one ``selectedIn`` edge. A record that ended without
    choosing — a standing decision that chose none, called off (``deprecated``),
    or replaced before selecting (``superseded``) — is EXCLUDED, and the
    predicate keys on the edges, never on the word.
    """
    if not isinstance(limit, int) or limit <= 0:
        return []
    rows = graph.ro_query(
        "MATCH (s)-[:selectedIn]->(e:Event) "
        f"WHERE ({_KIND_PREFILTER}) AND ({_FINISHED}) "
        "RETURN DISTINCT properties(e) ORDER BY e.startedAt DESC",
    ).result_set
    kept = [row[0] for row in rows
            if names_a_decision(row[0].get("eventKind"))]
    return kept[:limit]


def finished_decisions(graph, *, limit: int = 50) -> list[dict]:
    """Every decision whose deliberation ENDED, selection or not.

    The extent axis (``endedAt`` set) alone, independent of record status and
    selection — strictly wider than :func:`concluded_decisions`: this is the
    read that can still answer *"what was called off?"*. It exists so a caller
    needing the ended-without-selection population does not have to invert the
    concluded predicate by hand (an inversion of a rule is a second spelling of
    it).
    """
    return _decision_rows(graph, _FINISHED, limit)
