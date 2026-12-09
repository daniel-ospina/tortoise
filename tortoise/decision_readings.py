"""#15147 S10 — the numbers a decision saw, written when it concludes.

The design of record is
``docs/plans/2026-12-03-decision-process-and-options.md`` §6 (*"the reading: the
close-time record"*), and its shape is the one the goal-measurement design
already defines (``docs/plans/2026-11-11-goal-measurement-and-reasoning.md`` §3
row 1, §4) and :mod:`tortoise.goal_judgement` already reads:

    a reading is an ordinary ``:Event`` carrying ``value`` + ``unit`` + an as-of
    instant (``startedAt``) + a ``:Source``, wired ``(e)-[:aboutObject]->(o)``
    to the thing it measures. Readings APPEND — a correction is a new reading,
    never an edit.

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

1. **``create_event`` cannot set ``:Source`` — the provenance needs a SECOND
   write.** (measurement plan §3 row 1, 🟡, #11081 wave 5.) ``#7860``'s D10 makes
   a source mandatory for a machine reading, so this writer takes the second
   write: ``link_entities("references", <source url>, <reading id>,
   entity_label="Event")``, the door ``link_source_to_entity`` is reached
   through — no new surface, and no parallel provenance mechanism.
   ⚠️ **The edge it writes is LIVE-ONLY.** ``references`` whose source endpoint is
   a ``:Source`` is the shape the record carrier DECLINES
   (``projection/edges.py``, ``SOURCE_ENDPOINT_CANONICAL_RELS`` and the
   per-write caveat: it is reported through ``_log_identity_skip`` with
   ``drops_record=True``), so ``rebuild_all`` will not re-mint it. That is a
   residual of the shared shape, stated rather than glossed: the reading event
   AND its ``about*`` edge DO replay (``EventRecorded`` + ``about*`` are in
   ``RECORD_CARRIED_STRUCTURAL_RELS``), and the provenance survives in a durable
   form regardless — ``decisionId`` is a property on the reading, so after a
   rebuild "which decision produced this number" is still answerable from the
   record even though the ``:Source`` node link is gone.
   The source URL is ``decision:<id>``, the same synthetic-scheme convention
   ``_materialize_session_source`` uses for a session-named source
   (``session:<id>``). ``source_kind`` is the door's registered default
   (``document``): a dedicated ``decision`` source kind would be a vocabulary
   ADDITION, and #14910's rule plus the owner-gated ontology doc put that out of
   this subtask's scope.

2. **Nothing retires a superseded reading.** (row 2, ⛔.) A superseded reading
   has no retirement mechanism at this head — an :Event cannot be superseded and
   its status is not writable — so a correction can only APPEND. This writer is
   therefore idempotent per decision by an EXISTENCE test, not by retirement: the
   automatic close hook passes ``if_absent=True`` and a decision that already
   carries close readings is left alone (a re-issued selection must not append a
   second close record for the same close). A deliberate re-rank correction is a
   NEW call with ``if_absent=False``, which appends — and the two are ordered by
   the as-of instant (``startedAt``), which is the only ordering a reader has.
   ⛔ Do not read "newest wins" into this beyond ordering: nothing marks the older
   reading as superseded, and that gap is the design's, not something this module
   papers over with a marker of its own.

═══════════════════════════════════════════════════════════════════════════
WHERE IT IS CALLED FROM, AND WHICH EXISTING DOOR READS IT BACK
═══════════════════════════════════════════════════════════════════════════

:func:`close_readings` is called from the ONE place a decision becomes concluded:
the ``selectedIn`` arm of :meth:`TortoiseSDK.link_entities` (#15195's selection
door — which is also where ``endedAt`` is stamped and the menu edge is
self-healed). ⛔ **No MCP tool and no public SDK method was added** (#4282's
surface rule): the writer is a module function, and the readings are read back
through doors that already exist:

* ``tortoise_get_events(eventKind="measurement")`` — the readings' own event kind;
  each row carries ``value`` / ``unit`` / ``startedAt`` / ``decisionId`` /
  ``optionId`` / ``readingKind`` and the ``readingBasis*`` fields.
* ``tortoise_get_entity(<reading id>)`` — one reading, exactly.
* ``goal_judgement.latest_readings(sdk, <option id>)`` — the goal-measurement
  reader, UNCHANGED, for an option that is an ``:Object`` (the normal case: a
  minted option is a ``WorkItem``). It is the reader a judgement already uses, and
  a close reading is deliberately the same shape so that it can be.

⛔ ``latest_readings`` only knows ``aboutObject``. An option may be a ``:Point``
or ``:Subject`` (design §2: any epistemic endpoint is a valid option), and
``aboutObject`` on a non-Object id resolves to NOTHING at the write door
(``create_entity``'s #3586 handle arm), so the edge would be silently absent.
This module therefore picks the ``about*`` predicate from the OPTION'S OWN LABEL,
and a label outside the four epistemic ones is reported in the reply as
``unlinked`` rather than being written as an edge that lands nowhere.
"""
from __future__ import annotations

import logging
from typing import Any

from .lifecycle_vocabulary import is_decision_finished, names_a_decision

__all__ = [
    "CLOSE_READING_KIND",
    "CONFIDENCE_UNIT",
    "READING_EVENT_KIND",
    "close_readings",
    "stored_close_readings",
]

_logger = logging.getLogger(__name__)

#: The reading's ``eventKind``. ⛔ It is ``measurement`` ON PURPOSE — that is the
#: default :func:`tortoise.goal_judgement.latest_readings` filters on, so a close
#: reading is readable by the reader that already exists instead of needing a
#: second one. ``readingKind`` below is what tells a close reading apart from a
#: period measurement; the kind stays shared.
READING_EVENT_KIND = "measurement"

#: The discriminator on the reading: this is a decision's close record, not a
#: period measurement of an indicator. It is a PROPERTY, not a second event kind,
#: because the kind is what makes the reading readable by the existing reader.
CLOSE_READING_KIND = "decision-close"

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
    """Each option's node labels, keyed by the id the menu named.

    ONE read for the whole menu: the label decides the ``about*`` predicate, and
    four rel-probes per option would be four round trips for one answer.
    """
    if not option_ids:
        return {}
    rows = sdk._get_proj().g.ro_query(
        "MATCH (n) WHERE coalesce(n.id, n.eventId) IN $ids "
        "RETURN coalesce(n.id, n.eventId), labels(n)",
        params={"ids": list(option_ids)},
    ).result_set
    return {
        row[0]: [str(lbl) for lbl in (row[1] or []) if lbl]
        for row in rows
        if isinstance(row[0], str)
    }


def _about_rel(labels: list[str]) -> str | None:
    """The ``about*`` predicate that can address a node with these labels."""
    for label, rel in _ABOUT_REL_BY_LABEL:
        if label in labels:
            return rel
    return None


def _reading_name(decision_id: str, option_id: str) -> str:
    """The reading's ``name`` — the one human-readable handle on it."""
    return f"Close reading: {option_id} (decision {decision_id})"


def _already_recorded(sdk, decision_id: str) -> bool:
    """Does this decision already carry close readings?

    ⛔ An EXISTENCE test, not a retirement test — see the module docstring's gap 2.
    Scoped by ``decisionId`` so it answers for the decision's own records and not
    for another decision's readings about the same options.
    """
    rows = sdk._get_proj().g.ro_query(
        "MATCH (e:Event) WHERE e.decisionId = $d AND e.readingKind = $k "
        "RETURN count(e)",
        params={"d": decision_id, "k": CLOSE_READING_KIND},
    ).result_set
    try:
        return bool(rows and int(rows[0][0] or 0))
    except (TypeError, ValueError):
        return False


def close_readings(sdk, decision_id: str, *, if_absent: bool = False) -> dict:
    """Write ONE reading per option of a CONCLUDED decision.

    Returns ``{decision_id, as_of, written, unlinked, source_url, reason}``.

    ``reason`` is ``None`` when readings were written, and otherwise names why
    nothing was: ``"already recorded"`` (``if_absent=True`` and the decision
    carries close readings), ``"ended without a selection"`` (called off or
    replaced before concluding — design §6: *no winner, and no required close
    reading*), or ``"not a decision"`` / ``"not concluded"`` refusals never
    return — they RAISE, because a caller asking for a non-decision's close
    record has asked a question with no answer, and an empty list would read as
    "it has none".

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
    readings" and "the readings failed" must not look alike.
    """
    proj = sdk._get_proj()
    found = proj.g.ro_query(
        "MATCH (d:Event) WHERE d.id = $d OR d.eventId = $d "
        "RETURN coalesce(d.id, d.eventId), d.eventKind, d.endedAt LIMIT 1",
        params={"d": decision_id},
    ).result_set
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

    if if_absent and _already_recorded(sdk, resolved):
        return {"decision_id": resolved, "as_of": ended_at, "written": [],
                "unlinked": [], "source_url": None,
                "reason": "already recorded"}

    # The ranking — the SAME call the served read answers with, so the stored
    # number is the number that was on screen rather than a second calculation
    # that could drift from it. A ranking writes NOTHING (design §5 invariant 1),
    # which is what makes it safe to call here.
    ranking = sdk._rank_options(resolved)
    if not ranking.get("selected"):
        # Ended without choosing (called off / replaced before concluding).
        return {"decision_id": resolved, "as_of": ended_at, "written": [],
                "unlinked": [], "source_url": None,
                "reason": "ended without a selection"}

    labels_by_id = _option_labels(
        sdk, [row["option_id"] for row in ranking.get("options") or []])
    source_url = f"{SOURCE_URL_PREFIX}{resolved}"
    written: list[dict] = []
    unlinked: list[str] = []

    for row in ranking.get("options") or []:
        option_id = row["option_id"]
        value = row.get("confidence")
        node_basis = (row.get("basis") or {}).get("node")
        props: dict[str, Any] = {
            "decisionId": resolved,
            "optionId": option_id,
            "readingKind": CLOSE_READING_KIND,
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
        about: dict[str, Any] = {rel: option_id} if rel else {}
        if rel is None:
            # The reading is still written — the NUMBER exists and dropping it
            # would lose a measured fact — but the link that would make it
            # addressable from the option is reported instead of written as an
            # edge that lands nowhere (#3586's handle arm).
            unlinked.append(option_id)
        event = sdk._create_event(
            _reading_name(resolved, option_id),
            READING_EVENT_KIND,
            startedAt=ended_at,
            **about,
            **props,
        )
        reading_id = event.get("eventId") or event.get("id")
        # GAP 1 (see the module docstring): `:Source` needs this second write.
        # It is best-effort in the sense of never losing the READING — the number
        # is the record — but it is REPORTED, never swallowed: a reading whose
        # provenance link failed is in `provenance_unlinked` on the reply.
        if reading_id:
            sdk.link_entities("references", source_url, reading_id,
                              entity_label="Event")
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

    return {"decision_id": resolved, "as_of": ended_at, "written": written,
            "unlinked": unlinked, "source_url": source_url, "reason": None}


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
        "MATCH (e:Event) WHERE e.decisionId = $d AND e.readingKind = $k "
        "RETURN properties(e) ORDER BY e.startedAt DESC, e.eventId DESC",
        params={"d": decision_id, "k": CLOSE_READING_KIND},
    ).result_set
    return [row[0] for row in rows if row and isinstance(row[0], dict)]
