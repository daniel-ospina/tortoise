"""#15147 S10 — the numbers a decision saw, written when it concludes.

The design of record is
``docs/plans/2026-12-03-decision-process-and-options.md`` §6 (*"the reading: the
close-time record"*), and its shape is the one the goal-measurement design
already defines (``docs/plans/2026-11-11-goal-measurement-and-reasoning.md`` §3
row 1, §4) and :mod:`tortoise.goal_judgement` already reads:

    a reading is an ordinary ``:Event`` carrying ``value`` + ``unit`` + an as-of
    instant (``startedAt``) + a ``:Source``, wired from the event to the thing it
    measures by the ``about*`` predicate family (``aboutPoint``, ``aboutObject``,
    … — one member per measured kind, §3.2). Readings APPEND — a correction is a
    new reading, never an edit.

    (The family is spelled here as prose, never as a literal ``-[:`` pattern: the
    drift guard in ``tests/test_security.py`` inventories LITERAL edge-type
    spellings out of the whole text of every ``tortoise/**/*.py`` except
    ``security.py`` and ``sdk.py`` (which document the concept with examples), so a
    wildcard spelling would register a type named for the family — ``about`` — that
    no writer mints and :func:`tortoise.security.validate_rel_type` would reject.)

⛔ NOTHING HERE IS A NEW NODE KIND, A NEW TABLE OR A FIELD ON THE DECISION. The
close record is measurement data: the decision event still carries only its
menu and its selection edges, the numbers live where every other reading lives,
and this module adds no kind, no predicate and no property to the decision.

⛔ NOTHING ROLLS UP (#11934, #6792's operative half). One reading per option, and
no aggregate anywhere: no decision-level number, no ANDing of option readings
into a parent goal's achievement, no score. A reader that wants an ordering reads
the per-option values, which is what :meth:`TortoiseSDK._rank_options` does.

⛔ NOTHING IS STORED AS ``n.confidence`` (#11934 / #9063, design §5 invariant 2).
The number comes from :meth:`TortoiseEP.scenario` — the non-persisting arm — via
:meth:`TortoiseSDK._rank_options`, so it never reaches a node posterior. The
reading's ``value`` is a structural field, exactly as ONTOLOGY §4.7's value
placement rule requires, and "stored confidence stays Point-only" is untouched.

═══════════════════════════════════════════════════════════════════════════
WHY THE READING HAS ITS OWN ``eventKind`` (``decisionReading``)
═══════════════════════════════════════════════════════════════════════════

A close reading is an ordinary reading; it is **not** a period measurement of an
indicator, and the two must not be consumable as each other. An option is an
ordinary entity (design §2), so an option CAN also be an indicator — and
:func:`tortoise.goal_judgement.latest_readings` selects readings by
``eventKind`` alone and :func:`~tortoise.goal_judgement.judge` compares a reading
against a target **without checking that the units agree**. A close reading
written as ``measurement`` with ``unit='confidence'`` would therefore be a
candidate input to a goal whose target says ``>= 10 minutes``, and the state such
a judgement derives is a number nobody measured.

So the reading carries its own kind, and the existing reader still serves it —
``latest_readings`` takes ``event_kind`` **as a parameter**, documented for
exactly this: *"The event kind defaults to ``measurement`` but is a parameter
because the vocabulary for a machine reading is a downstream wave (#11081), and
this module must not become the thing that decides it."* One reader, one shape,
two kinds, no contamination:

    latest_readings(sdk, option_id)                      # period measurements
    latest_readings(sdk, option_id, event_kind=READING_EVENT_KIND)   # close records

═══════════════════════════════════════════════════════════════════════════
WHAT THE BASIS IS, AND WHY EVERY READING CARRIES ONE
═══════════════════════════════════════════════════════════════════════════

Design §10.1 settled this (*"stored numbers with a recorded basis"*): a scenario
starts from the committed numbers and **records which state it stood on**, because
a stored number and a freshly computed one are INDISTINGUISHABLE once written.
Confidence is overwritten, never versioned, so an audit trail of undated numbers
has no discount for staleness — the basis marker is what makes a stale number
*visible* rather than invisible.

The basis is the scenario's own ``basis`` dict (``ep.py::scenario``) plus the
per-node marker it returns, and the fields land as FLAT properties on the reading
so a reader sees them without parsing a blob (the ``judge_and_record`` precedent:
``comparator`` / ``threshold`` / ``readingAsOf`` on the judgement):

``readingBasis``                 the calculation kind — always ``scenario``
``readingBasisNode``             ⛔ the per-number marker, and the load-bearing one:
                                 ``scenario`` = the arm DERIVED this value;
                                 ``scenario-committed`` = nothing in the call
                                 reached the node, so the number reported is the
                                 graph's COMMITTED belief (a real answer, but not a
                                 derived one — this is what tells an auditor the
                                 number was not recomputed);
                                 ``not-computed`` = the arm could not answer for
                                 this option at all (see below), and the reading
                                 carries no ``value``
``readingBasisEpVersion``        the graph's EP epoch the calculation stood on
``readingBasisEpVersionStable``  whether that epoch moved during the run
``readingBasisBoundary``         the boundary mode (everything outside the scope
                                 keeps its committed belief)
``readingBasisApproximation``    the declared approximation
``readingBasisScopeKey``         a digest of the scope that was REQUESTED
``readingBasisSeed`` / ``…MaxIter`` / ``…Tol``
                                 the parameters the run ran under, so the number
                                 is reproducible from the record
``readingBasisIterations`` / ``…Converged``
                                 how the run ended

**An option the arm could not compute still gets a reading, with no ``value``.**
The alternative — dropping the row — makes "we weighed three and could only
number two" indistinguishable from "we weighed two", which is the silent-bound
class this repo's readers keep closing (:meth:`_rank_options` reports the same
row as ``confidence: None`` "never dropped, never fabricated"). ``value`` absent
is the honest spelling of "no number"; ``readingBasisNode='not-computed'`` says
why, and ``Reading.available`` is already ``False`` for it.

═══════════════════════════════════════════════════════════════════════════
THE TWO MEASUREMENT-SHAPE GAPS THIS INHERITS, AND WHAT IS DONE ABOUT EACH
═══════════════════════════════════════════════════════════════════════════

1. **``create_event`` cannot set ``:Source`` — the provenance rides the reading's
   own record.** (measurement plan §3 row 1, 🟡, #11081 wave 5.) ``#7860``'s D10
   makes a source mandatory for a machine reading. The reading's
   ``EventRecorded`` payload carries ``sourceUrl=source_url``, so
   ``_upsert_event`` -> ``_materialize_connector_source`` mints the
   ``(Source)-[:references]->(Event)`` edge on the live fold AND on
   ``rebuild_all`` (#16631) — one write, live and replay identical.
   ⛔ **A separate ``link_entities("references", …)`` call per reading was
   removed (#16700):** it took the journal-less ``link_source_to_entity`` door,
   which MERGEd the same Source node and the same edge the payload carrier
   already had (measured: identical node properties, one edge), at 12 graph
   statements per reading in the one door a decision conclusion waits on.
   ⛔ **AND THE EDGE IS VERIFIED, not assumed.** The fold's materialization is
   gated (an unwritable url, a declined carrier) and nothing re-issues the write
   for an option that already has its reading, so the written readings are
   probed in ONE lookup after the loop (``_provenance_linked_many``), and a
   reading without the edge is named in ``provenance_unlinked`` on the reply.
   The reading event, its ``about*``
   edges, and its ``Source`` link all replay (``rebuild_all`` parity pinned in
   ``tests/test_16631_readings_and_ephemeral_cache.py``), and ``decisionId``
   remains a durable property on the reading as well.
   The source URL is ``decision:<id>``, the same synthetic-scheme convention
   ``_materialize_session_source`` uses for a session-named source
   (``session:<id>``). ``source_kind`` is the door's registered default
   (``document``): a dedicated ``decision`` source kind would be a vocabulary
   ADDITION, and #14910's rule plus the owner-gated ontology doc put that out of
   this subtask's scope.

2. **Nothing retires a superseded reading.** (row 2, ⛔.) A superseded reading
   has no retirement mechanism at this head — an :Event cannot be superseded and
   its status is not writable — so a correction can only APPEND. Nothing here
   invents the missing mechanism: the older reading is **not** marked, and the
   only ordering a reader has is the as-of instant.
   What this DOES mean for the automatic close is that presence is tested **per
   option**, not per decision: a close write that failed halfway (or a decision
   whose menu grew) leaves the written options in place and the retry COMPLETES
   the record, where a per-decision test would either append duplicates or
   declare a partial record complete.

═══════════════════════════════════════════════════════════════════════════
WHERE IT IS CALLED FROM, AND WHICH EXISTING DOOR READS IT BACK
═══════════════════════════════════════════════════════════════════════════

:func:`close_readings` is called from the ONE place a decision becomes concluded:
the ``selectedIn`` arm of :meth:`TortoiseSDK.link_entities` (#15195's selection
door — which is also where ``endedAt`` is stamped and the menu edge is
self-healed). ⛔ **No MCP tool and no public SDK method was added** (#4282's
surface rule): the writer is a module function, and the readings are read back
through doors that already exist:

* ``tortoise_get_events(eventKind="decisionReading")`` — the readings' own kind;
  each row carries ``value`` / ``unit`` / ``startedAt`` / ``decisionId`` /
  ``optionId`` and the ``readingBasis*`` fields.
* ``tortoise_get_entity(<reading id>)`` — one reading, exactly.
* ``goal_judgement.latest_readings(sdk, <option id>,
  event_kind=READING_EVENT_KIND)`` — the goal-measurement reader, UNCHANGED: its
  ``event_kind`` parameter is the seam the design already left open for a
  machine-reading vocabulary.
* :func:`stored_close_readings` — the internal reader for the audit question
  "what did THIS decision write", which the ``about*`` edge cannot answer (that
  edge points at the option).

⛔ ``aboutObject`` only addresses an ``:Object``. An option may be a ``:Point``
or ``:Subject`` (design §2: any epistemic endpoint is a valid option), and
``aboutObject`` on a non-Object id resolves to NOTHING at the write door
(``create_entity``'s #3586 handle arm — no edge, no error), so the link would be
silently absent. This module therefore picks the ``about*`` predicate from the
OPTION'S OWN LABEL, and a label outside the four epistemic ones is reported in
the reply as ``unlinked`` rather than being written as an edge that lands nowhere.

⚠️ AND THE PREDICATE ALONE IS NOT ENOUGH — the DOOR has to pop it.
``create_entity(type='event')`` extracts exactly four carriers
(``aboutSubject``/``aboutObject``/``aboutPoint``/``aboutDocument``); any other
``about*`` key is in ``_META_KEYS``, so it is silently consumed — no edge, no
property, no error. ``aboutEvent`` is one of them, and an Event option IS reachable
from the public surface (``_file_decision``'s existence probe admits ``n:Event``).
So an Event option's link is written through the structural mint
(``proj.create_about_edge``, whose boolean is honest about a miss — unlike the
``MATCH … MERGE`` provenance door) and a mint that answers ``False`` is reported
in ``unlinked``. Without that, the reply said ``unlinked: []`` while the reading's
only link did not exist — the exact false-accept this module exists to remove.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .lifecycle_vocabulary import is_decision_finished, names_a_decision

__all__ = [
    "CONFIDENCE_UNIT",
    "READING_EVENT_KIND",
    "SOURCE_URL_PREFIX",
    "close_readings",
    "stored_close_readings",
]

_logger = logging.getLogger(__name__)

#: The reading's ``eventKind``.
#:
#: ⛔ NOT ``measurement``, and the module docstring's first section is the reason:
#: ``goal_judgement`` selects readings by kind and never compares units, so a
#: close reading filed as a period measurement is a candidate input to an
#: unrelated goal's judgement. The existing reader takes the kind as a PARAMETER
#: (documented for exactly this), so the shape is shared and the populations are
#: not.
READING_EVENT_KIND = "decisionReading"

#: The unit of an EP posterior mean — dimensionless, ``0..1``, the same number
#: ``_rank_options`` serves as ``confidence``. Not ``"%"``: the stored value is
#: the mean itself, and a percent unit would make ``0.42`` read as ``0.42%``.
CONFIDENCE_UNIT = "confidence"

#: Where a reading's provenance comes from: the decision record that asked for
#: the calculation. The scheme mirrors ``session:<id>`` — the convention
#: ``_materialize_session_source`` uses for a source named by an id.
SOURCE_URL_PREFIX = "decision:"

#: ``option label -> the about* predicate that can address it``.
#:
#: ⛔ The ORDER is ``_RESOLVE_BRANCHES``' own order for the four epistemic labels
#: (Point, Subject, Object, Event), and it matters: ``_resolve_entity`` answers
#: ONE branch per node (deduped by identity, first branch wins), so a hybrid
#: ``:Point:Event`` option resolves as a Point and ``aboutEvent`` would match
#: nothing. Picking the predicate from the same order the resolver uses is what
#: keeps "the label I chose" and "the edge that lands" the same fact.
_ABOUT_REL_BY_LABEL: tuple[tuple[str, str], ...] = (
    ("Point", "aboutPoint"),
    ("Subject", "aboutSubject"),
    ("Object", "aboutObject"),
    ("Event", "aboutEvent"),
)

#: The labels :func:`_option_labels` probes — the same four, and the same list
#: ``sdk._file_decision`` uses for its own existence probe.
_EPISTEMIC_LABELS: tuple[str, ...] = ("Point", "Subject", "Object", "Event")

#: The ``about*`` carriers ``create_entity(type='event')`` POPS AND WIRES ITSELF.
#:
#: ⛔ Everything else in ``_ABOUT_REL_BY_LABEL`` is in ``_META_KEYS`` — the door's
#: extra-props skip set — so passing it as a prop is a SILENT DROP: no edge, no
#: property, no error. ``aboutEvent`` is the one such predicate this module can
#: choose, and it is wired separately (see ``close_readings``).
_CREATE_EVENT_ABOUT_RELS: frozenset[str] = frozenset({
    "aboutSubject", "aboutObject", "aboutPoint", "aboutDocument",
})

#: ``scenario basis key -> the reading property it is recorded as``.
#:
#: ⛔ DERIVED FROM THE SCENARIO'S OWN DICT, never re-typed: a field the arm adds
#: later is one line here, and one it renames cannot silently keep being written
#: under an old name (the property would simply stop appearing, which the test
#: that pins this tuple catches).
_BASIS_FIELDS: tuple[tuple[str, str], ...] = (
    ("readingBasis", "kind"),
    ("readingBasisEpVersion", "ep_version"),
    ("readingBasisEpVersionStable", "ep_version_stable"),
    ("readingBasisBoundary", "boundary"),
    ("readingBasisApproximation", "approximation"),
    ("readingBasisScopeKey", "scope_key"),
    ("readingBasisSeed", "seed"),
    ("readingBasisMaxIter", "max_iter"),
    ("readingBasisTol", "tol"),
    ("readingBasisIterations", "iterations"),
    ("readingBasisConverged", "converged"),
)


def _option_labels(sdk, option_ids: list[str]) -> dict[str, list[str]]:
    """Each option's epistemic labels, keyed by the id the menu named.

    ONE round trip for the whole menu, in the shape the repo measures as bounded:
    a **label-anchored** UNION of index-keyed lookups (the ``_resolve_entity``
    spelling). ⛔ NOT ``MATCH (n) WHERE coalesce(n.id, n.eventId) IN $ids`` —
    that anchors on no label and no index and scans EVERY node in the graph, the
    cost ``goal_judgement.latest_readings``' docstring records for this shape.
    """
    if not option_ids:
        return {}
    ids = list(option_ids)
    # ⛔ BOTH columns are ALIASED: FalkorDB refuses a UNION whose branches do not
    # agree on the column NAMES ("All sub queries in a UNION must have the same
    # column names") — measured on the unaliased spelling, where the coalesce
    # expression's auto-generated name differed per branch.
    union = " UNION ".join(
        f"MATCH (n:{label}) WHERE n.id IN $ids OR n.eventId IN $ids "
        f"RETURN coalesce(n.id, n.eventId) AS node_id, '{label}' AS label"
        for label in _EPISTEMIC_LABELS
    )
    rows = sdk._get_proj().g.ro_query(union, params={"ids": ids}).result_set
    found: dict[str, list[str]] = {}
    for row in rows:
        node_id, label = row[0], row[1]
        if isinstance(node_id, str) and node_id:
            found.setdefault(node_id, []).append(str(label))
    missing = [i for i in ids if i not in found]
    lookup = getattr(sdk, "_lookup_nodes_in_record", None)
    if missing and callable(lookup):
        hits = lookup(missing, labels=tuple(_EPISTEMIC_LABELS))
        for rid, (rlabel, _rprops) in hits.items():
            if isinstance(rid, str) and rid and isinstance(rlabel, str):
                found.setdefault(rid, []).append(rlabel)
                for k in (_rprops.get("id"), _rprops.get("eventId")):
                    if (isinstance(k, str) and k and k in ids
                            and rlabel not in found.setdefault(k, [])):
                        found[k].append(rlabel)
    return found


def _about_rel(labels: list[str]) -> str | None:
    """The ``about*`` predicate that can address a node with these labels."""
    for label, rel in _ABOUT_REL_BY_LABEL:
        if label in labels:
            return rel
    return None


def _reading_name(decision_id: str, option_id: str) -> str:
    """The reading's ``name`` — the one human-readable handle on it."""
    return f"Close reading: {option_id} (decision {decision_id})"


def _recorded_readings_need_journal(sdk, decision_id: str,
                                     out: dict[str, str]) -> bool:
    """True when the hot graph misses an option the decision weighed."""
    expected: set[str] | None = None
    truth_reader = getattr(sdk, "_truth_store_participation", None)
    if callable(truth_reader):
        try:
            part = truth_reader(decision_id, force=True)
        except Exception:  # noqa: BLE001, RUF100
            part = None
        if isinstance(part, dict):
            expected = {
                m for m in (part.get("members") or [])
                if isinstance(m, str) and m
            } | {
                m for m in (part.get("selected") or [])
                if isinstance(m, str) and m
            }
    if expected is None:
        try:
            expected = set(_menu_option_ids(sdk, decision_id))
        except Exception:  # noqa: BLE001, RUF100
            return True
    return bool(expected - set(out))


def _recorded_readings(sdk, decision_id: str) -> dict[str, str]:
    """The close readings this decision already has, as ``option id -> reading id``.

    ⛔ PER OPTION, not per decision. A close write that failed halfway leaves the
    options before the failure recorded; a per-decision yes/no would then either
    declare the partial record complete (silently losing the rest) or append
    duplicates of the ones already there. With this map, the retry writes exactly
    the missing rows and a re-issued selection writes none — and the reading id
    is kept so the retry can also re-CHECK the provenance of the rows it does not
    rewrite (a ``:Source`` link that never landed cannot be reported a second
    time if the retry only knows the option is present).
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.decisionId = $d AND e.eventKind = $k "
        "RETURN e.optionId, coalesce(e.eventId, e.id)",
        params={"d": decision_id, "k": READING_EVENT_KIND},
    ).result_set
    out: dict[str, str] = {}
    for row in rows:
        option_id = row[0]
        if isinstance(option_id, str) and option_id:
            out[option_id] = row[1] if isinstance(row[1], str) else ""
    pg_scope = sdk._pg_record_scope()
    if pg_scope is not None:
        org_id, graph_id = pg_scope
        with sdk._scoped_pg_record(org_id) as (_conn, cur):
            cur.execute(
                "SELECT node_key, event_id, id, props FROM public.event "
                "WHERE org_id = %s AND graph_id = %s AND event_kind = %s "
                "AND props->>'decisionId' = %s",
                (org_id, graph_id, READING_EVENT_KIND, decision_id),
            )
            for _key, _eid, _id, _props in cur.fetchall() or ():
                props = _props if isinstance(_props, dict) else {}
                option_id = props.get("optionId")
                rid = _id or _eid or _key
                if isinstance(option_id, str) and option_id and rid:
                    out.setdefault(option_id, str(rid))
    elif getattr(sdk, "_event_log_path", None) and (
        not out or _recorded_readings_need_journal(sdk, decision_id, out)
    ):
        lookup = getattr(sdk, "_lookup_nodes_by_label_in_record", None)
        if callable(lookup):
            try:
                hits = lookup(None, labels=("Event",))
            except Exception:  # noqa: BLE001, RUF100 — record read is best-effort
                hits = {}
            for (_lbl, rid), props in (hits or {}).items():
                if not isinstance(props, dict):
                    continue
                if (props.get("eventKind") == READING_EVENT_KIND
                        and props.get("decisionId") == decision_id):
                    option_id = props.get("optionId")
                    if isinstance(option_id, str) and option_id and rid:
                        out.setdefault(option_id, str(rid))
    return out


def _menu_option_ids(sdk, decision_id: str) -> list[str]:
    """The options the decision WEIGHED — from the ranking's own derivation.

    ⛔ IDS, not a count. A count cannot answer "is every weighed option
    recorded": a deleted option leaves its reading behind (the ``:Event``
    survives the entity; the ``consideredIn`` edge does not) and a menu that then
    GROWS can reach the same cardinality with a gap inside it — the arithmetic
    says "complete" while a weighed option has no reading at all.

    ⛔ AND THE POPULATION IS `participation_roles`', NOT A SECOND QUERY. The
    coverage gate must ask about exactly the ids `_rank_options` writes
    ``optionId`` from, and its own Cypher spells the member key
    ``coalesce(o.id, o.name)``. A local spelling that adds ``o.eventId`` — which
    an earlier cut of this function did — is a DIFFERENT set: an option carrying
    ``eventId`` but no ``id`` made the gate ask for an id the readings can never
    carry (so it never fired), and two options whose ``id``/``eventId`` cross
    collapsed to one element (so it fired with a weighed option unrecorded). One
    derivation, borrowed.
    """
    from .decide_wiring import participation_roles

    return sorted(participation_roles(
        sdk, decision_id, force_record=True)["roles"])


def _provenance_linked_many(sdk, reading_ids: list[str],
                            source_url: str) -> set[str]:
    """The readings among ``reading_ids`` that carry their ``:Source`` link.

    ⛔ ASKED, NOT ASSUMED. The fold's carrier (``_materialize_connector_source``)
    can decline, and nothing re-issues the write for a reading that already
    exists — so the only way to know a reading HAS its mandatory source is to ask
    the graph. ``:Source {url}`` is index-keyed and both identity spellings are
    matched, so ONE lookup answers for the whole call (#16700).
    """
    ids = [r for r in reading_ids if isinstance(r, str) and r]
    if not ids:
        return set()
    rows = sdk._get_proj().g.ro_query(
        "MATCH (s:Source {url: $u})-[:references]->(e:Event) "
        "WHERE e.id IN $rs OR e.eventId IN $rs "
        "RETURN e.id, e.eventId",
        params={"u": source_url, "rs": ids},
    ).result_set
    found: set[str] = set()
    for row in rows or []:
        for value in tuple(row)[:2]:
            if isinstance(value, str) and value:
                found.add(value)
    missing = [rid for rid in ids if rid not in found]
    if missing:
        proj = sdk._get_proj()
        _source_resident = any(
            h.get("label") == "Source"
            for h in proj._resolve_entity(
                source_url, by_id=True, by_eventId=True, by_url=True)
        )
        cold_missing = [
            rid for rid in missing
            if (not _source_resident
                or not any(
                    h.get("label") in _EPISTEMIC_LABELS
                    for h in proj._resolve_entity(
                        rid, by_id=True, by_eventId=True, by_url=True)
                ))
        ]
        if cold_missing:
            has_source_edge = getattr(sdk, "_has_event_source_edge_in_record", None)
            if callable(has_source_edge):
                for rid in cold_missing:
                    if has_source_edge(rid, source_url):
                        found.add(rid)
    return found


def _about_linked(sdk, reading_id: str, option_id: str) -> bool:
    """Is the reading actually addressed FROM its option?

    ⛔ ASKED, NOT ASSUMED, for the same reason as ``_provenance_linked_many`` above:
    every writer of this edge can no-op without raising (the create door's four
    carriers on an unresolvable handle, ``create_about_edge`` on an endpoint it
    cannot resolve), and nothing re-issues the write for an option that is already
    recorded. A reply that INFERRED the link from "the reading exists" would
    report a record it never had — and would retire the report of a real gap on
    the next retry, which is the silence this probe removes. Anchored on
    ``:Event`` and keyed on both identity spellings, the way ``_resolve_entity``
    documents (``Event.id == eventId`` for current writes, ``eventId``-only
    legacy nodes included).

    ⛔ THE ``WITH e`` IS LOAD-BEARING, NOT FORMATTING (#6976). The anchor is
    chosen by the first clause's ``WHERE``; the second ``MATCH`` re-binds ``e``
    as a pattern endpoint, and on the canonical 6.0.1 instance an unbarred
    re-binding DROPS the predicate — the RAW statement then counts *other*
    events' ``about*`` edges and cannot tell this reading's link from a
    sibling's. The barrier keeps this an ask about ``$r``'s OWN edges. Measured
    on FalkorDB 6.0.1 (graph module 60001) with two readings and the ``about*``
    edge on the OTHER one: the unbarriered statement returns ``count=1`` for the
    reading that carries none (``count=21`` once twenty more events each carry
    an ``about*`` edge to the same option — the count is the FOREIGN edges), and
    ``0`` with the barrier. The static rail that keeps this barrier is
    ``tests/test_relationships_bounded.py::test_no_query_loses_its_id_predicate``;
    the embedded engine the unit lane runs this test on BINDS the unbarriered
    shape (measured by removing the barrier), as does the docker pin the lane
    and CI share (``tools/test_lane.py``'s ``LANE_IMAGE_PIN``,
    ``falkordb/falkordb-server:v4.20.6`` — distinct from the ``v4.20.4`` the
    self-host stack pins in ``docker-compose.yml``), so no lane can see the
    defect behaviourally.

    ⛔ AND THE DISPATCHED PROBE IS ALREADY PROTECTED, which is why no engine
    here disagrees with this one — not even 6.0.1. ``sdk._get_proj().g`` is a
    ``_GuardedGraph`` whose ``ro_query`` applies
    ``cypher_guard._predicate_drop_barrier`` when the engine is >=
    ``_PREDICATE_DROP_AFFECTED_FROM`` — so the unbarriered shape above is never
    actually sent on 6.0.1, and this line is defence in depth rather than the
    only thing holding the line. What it IS load-bearing for is the SOURCE: the
    static rail inventories the written Cypher, and that rail — not any
    behavioural test — is this shape's real fail-before.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.id = $r OR e.eventId = $r "
        "WITH e "
        "MATCH (e)-[rel]->(o) WHERE type(rel) STARTS WITH 'about' "
        "AND (o.id = $o OR o.eventId = $o) RETURN count(rel)",
        params={"r": reading_id, "o": option_id},
    ).result_set
    try:
        if bool(rows and int(rows[0][0] or 0)):
            return True
    except (TypeError, ValueError):
        pass
    proj = sdk._get_proj()
    option_resident = any(
        h.get("label") in _EPISTEMIC_LABELS
        for h in proj._resolve_entity(
            option_id, by_id=True, by_eventId=True, by_url=True)
    )
    reading_resident = any(
        h.get("label") in _EPISTEMIC_LABELS
        for h in proj._resolve_entity(
            reading_id, by_id=True, by_eventId=True, by_url=True)
    )
    if not option_resident or not reading_resident:
        lookup = getattr(sdk, "_lookup_nodes_in_record", None)
        option_in_record = (
            option_resident
            or (callable(lookup)
                and lookup([option_id], labels=_EPISTEMIC_LABELS).get(option_id)
                is not None)
        )
        reading_in_record = (
            reading_resident
            or (callable(lookup)
                and lookup([reading_id], labels=_EPISTEMIC_LABELS).get(reading_id)
                is not None)
        )
        has_edge = getattr(sdk, "_has_edge_in_record", None)
        if (option_in_record and reading_in_record
                and callable(has_edge)):
            for _label, rel in _ABOUT_REL_BY_LABEL:
                if has_edge(reading_id, option_id, rel, force=True):
                    return True
    return False


def _unlinked_options(sdk, recorded: dict[str, str]) -> list[str]:
    """The recorded options whose reading carries no ``about*`` link to them.

    ⛔ THE ROWS A CALL DOES NOT REWRITE ARE STILL CHECKED. Nothing re-issues the
    ``about*`` write for an option that already has its reading, so a gap reported
    only by the call that created the row would be retired by the next retry's
    silence — the invariant ``provenance_unlinked`` states for ``:Source``, and
    the reason BOTH exits report BOTH gaps.
    """
    return sorted(
        option_id for option_id, reading_id in recorded.items()
        if not reading_id or not _about_linked(sdk, reading_id, option_id))


_CURRENT_VISIBILITY: ContextVar[Any] = ContextVar("decision_readings_visibility", default=None)


@contextmanager
def visibility_scope(visibility: Any):
    """Bind a visibility policy for selection-triggered close readings."""
    token = _CURRENT_VISIBILITY.set(visibility)
    try:
        yield
    finally:
        _CURRENT_VISIBILITY.reset(token)


def current_visibility() -> Any:
    return _CURRENT_VISIBILITY.get()


def close_readings(sdk, decision_id: str, *, if_absent: bool = True,
                   visibility: Any = None) -> dict:
    """Write ONE reading per option of a CONCLUDED decision.

    Returns ``{decision_id, as_of, written, skipped, unlinked,
    provenance_unlinked, source_url, reason}``.

    ``reason`` is ``None`` when readings were written (or completed), and
    otherwise names why nothing was: ``"already recorded"`` (every option
    already has a reading), or ``"ended without a selection"`` (called off or
    replaced before concluding — design §6: *no winner, and no required close
    reading*). ``skipped`` names the options that already had one; ``unlinked``
    names option ids whose reading exists but carries NO ``about*`` edge to them;
    ``provenance_unlinked`` names readings whose mandatory ``:Source`` link did
    not land. ⛔ Both gap lists are re-CHECKED on every exit and on BOTH
    ``if_absent`` arms, not only on the rows a call writes — see
    ``_unlinked_options``.

    ``if_absent`` — ⛔ **``True`` is the default, and it is the IDEMPOTENT arm.**
    ``True`` writes only the readings that are MISSING, so a re-issued selection
    writes nothing and a close write that failed part-way is COMPLETED. ``False``
    writes a full record per option even where one exists — and nothing at this
    head retires a superseded reading (GAP 2 in the module docstring), so that arm
    leaves duplicates that no reader can tell from a correction. Pass ``False``
    only when a second record is genuinely wanted; the default is the safe arm
    because the unsafe one used to be BOTH the default and the undocumented one.

    ⛔ **No winner, no close record.** A decision that ended without a selection
    (`deprecated`, or `superseded` before concluding) writes nothing here. The
    design PERMITS per-option readings for what had been weighed in that case,
    but does not require them; this writer takes the narrower option, because a
    reading with no conclusion behind it is a number whose "what did we decide"
    half does not exist, and a reader cannot tell it from a concluded decision's.
    The rank itself is still answerable while the decision is open — that is what
    ``_rank_options`` is for.

    Errors PROPAGATE. The caller (the selection door) decides its own posture;
    this function does not swallow a failure into an empty result, because "no
    readings" and "the readings failed" must not look alike — and because the
    per-option presence test makes the retry a COMPLETION rather than a
    duplicate.
    """
    if visibility is None:
        visibility = _CURRENT_VISIBILITY.get()
    proj = sdk._get_proj()
    found = proj.g.ro_query(
        "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
        "RETURN coalesce(d.id, d.eventId), d.eventKind, d.endedAt LIMIT 1",
        params={"d": decision_id},
    ).result_set
    if not found:
        lookup = getattr(sdk, "_lookup_nodes_in_record", None)
        if callable(lookup):
            hit = lookup([decision_id], labels=("Event",)).get(decision_id)
            if hit is not None:
                _lbl, _props = hit
                _did = (_props.get("id") or _props.get("eventId")
                        or decision_id)
                found = [[
                    _did,
                    _props.get("eventKind"),
                    _props.get("endedAt"),
                ]]
                mark_skipped = getattr(sdk, "_mark_cache_skipped_write", None)
                if callable(mark_skipped):
                    mark_skipped()
    if not found:
        raise ValueError(
            f"close_readings: {decision_id!r} names no Event. A close reading "
            "belongs to a decision Event (`eventKind: decision`) that has "
            "concluded")
    resolved, event_kind, ended_at = found[0]
    if not names_a_decision(event_kind):
        raise ValueError(
            f"close_readings: {decision_id!r} is an Event of kind "
            f"{event_kind!r}, not a decision — only a decision has options to "
            "record numbers for")
    if not is_decision_finished(ended_at):
        raise ValueError(
            f"close_readings: the decision {decision_id!r} has not ended "
            "(no `endedAt`), so there is no close to record. The numbers it has "
            "weighed so far are a READ (`tortoise_rank_options`), not a record; "
            "concluding it (a `selectedIn` edge) writes them")

    def _admitted_option(oid: object) -> bool:
        if visibility is None:
            return True
        if not isinstance(oid, str) or not oid:
            return False
        allowed_ids = getattr(visibility, "allowed_ids", None)
        if allowed_ids is not None and oid not in allowed_ids:
            return False
        return bool(visibility.allows_node(oid))

    recorded: dict[str, str] = (_recorded_readings(sdk, resolved)
                               if if_absent else {})
    if visibility is not None:
        recorded = {k: v for k, v in recorded.items() if _admitted_option(k)}
    source_url = f"{SOURCE_URL_PREFIX}{resolved}"
    # ⛔ GAP REPORTING READS THE ROWS THAT EXIST, ON BOTH ARMS. On
    # `if_absent=False` `recorded` is empty BY DESIGN (every option is rewritten),
    # but the rows already in the graph are still rows whose links can be missing —
    # so keying the probes on `recorded` alone would let a caller retire a real gap
    # by switching arms. This is the ONE place that decides it, and every exit
    # reports it: neither gap's write can be re-issued for an option that already
    # has its reading, so a reply that only reported what THIS call wrote would
    # retire the gap on the next retry — the silence that makes a
    # fixed-but-unreported defect invisible. No existing rows costs one lookup.
    existing: dict[str, str] = (recorded if if_absent
                                else _recorded_readings(sdk, resolved))
    if visibility is not None:
        existing = {k: v for k, v in existing.items() if _admitted_option(k)}
    recorded_unlinked: list[str] = _unlinked_options(sdk, existing)
    _existing_ids = [rid for rid in existing.values() if rid]
    _existing_linked = _provenance_linked_many(sdk, _existing_ids, source_url)
    recorded_provenance: list[str] = sorted(
        reading_id for reading_id in _existing_ids
        if reading_id not in _existing_linked)

    if recorded:
        # ⛔ COVERAGE, not cardinality: every option the decision WEIGHED must
        # have a reading. Equal counts are not that answer.
        menu_ids = _menu_option_ids(sdk, resolved)
        truth_reader = getattr(sdk, "_truth_store_participation", None)
        if callable(truth_reader):
            try:
                truth_part = truth_reader(resolved, force=True)
            except Exception:  # noqa: BLE001, RUF100
                truth_part = None
            if isinstance(truth_part, dict):
                for _mid in [*(truth_part.get("members") or []),
                             *(truth_part.get("selected") or [])]:
                    if (isinstance(_mid, str) and _mid
                            and _mid not in menu_ids):
                        menu_ids.append(_mid)
        if visibility is not None:
            menu_ids = [oid for oid in menu_ids if _admitted_option(oid)]
        if menu_ids and set(menu_ids) <= set(recorded):
            # Nothing left to write — the common re-issued-selection case,
            # answered without paying for a scenario run.
            return {"decision_id": resolved, "as_of": ended_at, "written": [],
                    "skipped": sorted(recorded),
                    "unlinked": recorded_unlinked,
                    "provenance_unlinked": recorded_provenance,
                    "source_url": source_url,
                    "reason": "already recorded"}

    # The ranking — the SAME call the served read answers with, so the stored
    # number is the number that was on screen rather than a second calculation
    # that could drift from it. A ranking writes NOTHING (design §5 invariant 1),
    # which is what makes it safe to call here.
    ranking = sdk._rank_options(
        resolved, visibility=visibility, _force_record=True)
    if not ranking.get("selected"):
        # Ended without choosing (called off / replaced before concluding). ⚠️ The
        # gaps are still reported: rows can exist here only if the decision was
        # concluded once and un-concluded (or written round this door), and a row
        # with no link is exactly the fact this exit must not hide. `source_url` is
        # None unless such rows exist — this exit writes nothing, so with no rows
        # there is no provenance to name (a caller logging it must not record a
        # close record that does not exist).
        return {"decision_id": resolved, "as_of": ended_at, "written": [],
                "skipped": sorted(recorded),
                "unlinked": recorded_unlinked,
                "provenance_unlinked": recorded_provenance,
                "source_url": source_url if existing else None,
                "reason": "ended without a selection"}

    rows = ranking.get("options") or []
    pending = [row for row in rows if row["option_id"] not in recorded]
    labels_by_id = _option_labels(sdk, [row["option_id"] for row in pending])
    written: list[dict] = []
    unlinked: list[str] = list(recorded_unlinked)
    provenance_unlinked: list[str] = list(recorded_provenance)
    from .sdk import _composite_write_scope
    with _composite_write_scope():
        _write_pending(
            pending, sdk=sdk, resolved=resolved, ended_at=ended_at,
            ranking=ranking, source_url=source_url,
            labels_by_id=labels_by_id, proj=proj, written=written,
            unlinked=unlinked,
        )

    # GAP 1 (see the module docstring): the payload carrier cannot report its
    # own miss, so the readings this call wrote are VERIFIED in one lookup.
    _written_ids = [row["reading_id"] for row in written if row.get("reading_id")]
    _written_linked = _provenance_linked_many(sdk, _written_ids, source_url)
    for _rid in _written_ids:
        if _rid not in _written_linked:
            _logger.warning(
                "close reading %s for decision %s has NO :Source link",
                _rid, resolved)
            provenance_unlinked.append(_rid)

    return {"decision_id": resolved, "as_of": ended_at, "written": written,
            "skipped": sorted(recorded),
            # ⛔ BOTH GAP LISTS ARE SORTED AT THE RETURN, not only at the seed: the
            # loop appends the rows it just created, so a mixed reply (one
            # recorded gap, one new) would otherwise come back in a different
            # order from the fast exit's — the same field, two exits, two orders.
            # ⛔ AND `unlinked` IS COLLAPSED: it names OPTION IDS, one entry per
            # option, and on the `if_absent=False` arm the seed (the gaps the rows
            # already in the graph carry) overlaps the loop (the same option,
            # rewritten) — so without the dedupe one defect would read as two, to
            # the very caller the field exists for. `provenance_unlinked` names
            # READING ids and cannot collide: a re-write mints a NEW reading.
            "unlinked": sorted(set(unlinked)),
            "provenance_unlinked": sorted(provenance_unlinked),
            "source_url": source_url,
            "reason": None if written else "already recorded"}



def _write_pending(pending: list[dict], *, sdk, resolved: str,
                   ended_at: str, ranking: dict, source_url: str,
                   labels_by_id: dict, proj: Any, written: list[dict],
                   unlinked: list[str]) -> None:
    """Write one reading per pending option — the selection door's sub-writes.

    ⛔ Runs inside the SDK's COMPOSITE-WRITE scope (#16804, #16700): these
    readings are internal sub-writes of the `selectedIn` door (it surfaces
    counts and ids, never a per-write advisory), so the 400-row connection
    scan and the relation-pair graph reads each reading would otherwise pay
    are skipped.
    """
    if pending:
        for row in pending:
            option_id = row["option_id"]
            value = row.get("confidence")
            node_basis = (row.get("basis") or {}).get("node")
            props: dict[str, Any] = {
                "decisionId": resolved,
                "optionId": option_id,
                "readingBasisNode": node_basis,
            }
            # ⛔ The basis, one property per field, from the scenario's own dict.
            # `None` is SKIPPED rather than written: Cypher cannot store a null, and a
            # property that is present-but-empty would claim the run reported it.
            basis = ranking.get("basis") or {}
            for prop, key in _BASIS_FIELDS:
                if basis.get(key) is not None:
                    props[prop] = basis[key]
            if value is not None:
                props["value"] = value
                props["unit"] = CONFIDENCE_UNIT
            # ⛔ No `rank` and no `role` are stored, and that is a decision rather
            # than an omission: both are DERIVED (`_rank_options` re-derives the
            # ordering from the values, and `participation_roles` derives the role
            # from the menu/selection edges — #15147 S4's `OVERRIDES`). A stored copy
            # would be a cache that can only ever disagree with its inputs.
            rel = _about_rel(labels_by_id.get(option_id) or [])
            about: dict[str, Any] = (
                {rel: option_id} if rel in _CREATE_EVENT_ABOUT_RELS else {})
            if rel is None:
                # The reading is still written — the NUMBER exists and dropping it
                # would lose a measured fact — but the link that would make it
                # addressable from the option is reported instead of written as an
                # edge that lands nowhere (#3586's handle arm).
                unlinked.append(option_id)
            # #16631: `sourceUrl=source_url` on the EventRecorded payload is the ONE
            # writer of `(Source {url: decision:<id>})-[:references]->(Event)` — the
            # fold's `_materialize_connector_source` wires it live AND on
            # `rebuild_all`. Verified after the loop, never re-written (#16700).
            event = sdk._create_event(
                _reading_name(resolved, option_id),
                READING_EVENT_KIND,
                startedAt=ended_at,
                sourceUrl=source_url,
                **about,
                **props,
            )
            reading_id = event.get("eventId") or event.get("id")
            needs_mint = (rel is not None
                          and rel not in _CREATE_EVENT_ABOUT_RELS
                          and bool(reading_id))
            # ⛔ THE DOOR DOES NOT POP THIS CARRIER (`_CREATE_EVENT_ABOUT_RELS`), so
            # passing it as a prop would be a SILENT DROP — no edge, no property, no
            # error — and `unlinked` would claim a link the graph does not hold. Wire
            # it through the structural mint instead: it emits the record carrier
            # (`about*` is in `RECORD_CARRIED_STRUCTURAL_RELS`), and its boolean is
            # HONEST about a miss (unlike the `MATCH … MERGE` provenance door), so the
            # miss is reported rather than assumed away. The target label comes from
            # the rel (`STRUCTURAL_REL_LABELS`), the same scope the about-seam passes:
            # without it the target resolves through a label-agnostic union and a
            # same-spelling node of another label could win the edge.
            if needs_mint:
                from .projection.edges import STRUCTURAL_REL_LABELS

                _target_label = STRUCTURAL_REL_LABELS[rel]
                _about_wired = proj.create_about_edge(
                    reading_id, option_id, rel,
                    target_label=_target_label)
                if not _about_wired and isinstance(option_id, str):
                    _hit = sdk._lookup_nodes_in_record(
                        [option_id], labels=(_target_label,)).get(option_id)
                    if _hit is not None:
                        _tprops = dict(_hit[1] or {})
                        _tgt = (
                            _tprops.get("id")
                            or (_tprops.get("eventId")
                                if _target_label == "Event" else None)
                            or option_id)
                        _about_edge_rc = sdk._record_structural_edge({
                            "edge_type": rel,
                            "src": reading_id,
                            "src_label": "Event",
                            "tgt": str(_tgt),
                            "tgt_label": _target_label,
                        })
                        if _about_edge_rc is True:
                            sdk._mark_cache_skipped_write()
                            _about_wired = True
                if not _about_wired:
                    _logger.warning(
                        "close reading %s for decision %s has NO %s link to its "
                        "option %s", reading_id, resolved, rel, option_id)
                    unlinked.append(option_id)
            written.append({
                "reading_id": reading_id,
                "option_id": option_id,
                "value": value,
                "unit": props.get("unit"),
                "basis": {"kind": basis.get("kind"), "node": node_basis,
                          "ep_version": basis.get("ep_version")},
                "about": rel,
                "source_url": source_url,
            })



def stored_close_readings(sdk, decision_id: str) -> list[dict]:
    """The close readings recorded FOR a decision, newest as-of first.

    An internal reader (no surface), for the audit question "what numbers did
    this decision write" and for the tests that pin the shape. An agent reads the
    same rows through ``tortoise_get_events`` / ``tortoise_get_entity`` — see the
    module docstring's door list.

    ⚠️ It answers about the DECISION, and that is the one thing ``decisionId`` on
    the reading buys that the ``about*`` edge cannot: the edge points at the
    OPTION (what the number measures), so "every reading this decision wrote" is
    not a traversal from the decision — it is this property.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.decisionId = $d AND e.eventKind = $k "
        "RETURN properties(e) ORDER BY e.startedAt DESC, e.eventId DESC",
        params={"d": decision_id, "k": READING_EVENT_KIND},
    ).result_set
    return [row[0] for row in rows if row and isinstance(row[0], dict)]
