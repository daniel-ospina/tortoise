"""#15147 — the DECISION's own read rules, in one place.

A decision is an ``:Event`` with a lifecycle (``docs/plans/2026-12-03-decision-process-and-options.md``
§1). Its state is decided by THREE fields — ``endedAt``, ``outcome`` and the
``status`` word — and the word alone cannot answer the two questions a reader
actually has:

* **is it finished?** — ``endedAt`` is set. (A ``live`` decision may be open OR
  concluded, so the word gets this wrong.)
* **did it conclude?** — ``endedAt`` is set **and** an outcome is recorded, where
  the outcome is an option id or the literal ``none``.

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

from .lifecycle_vocabulary import (
    DECISION_EVENT_KIND,
    DECISION_OUTCOME_NONE,
    is_decision_concluded,
    is_decision_finished,
)

__all__ = [
    "DECISION_EVENT_KIND",
    "DECISION_OUTCOME_NONE",
    "concluded_decisions",
    "finished_decisions",
    "is_decision_concluded",
    "is_decision_finished",
    "stored_event_lifecycle",
]

#: The KIND half of the read — :func:`~tortoise.lifecycle_vocabulary.names_a_decision`
#: as a Cypher predicate, namespaces and WHITESPACE included.
#:
#: ⛔ MIRRORED, not derived: Cypher cannot call the Python predicate. The two
#: must still answer ONE question, because they sit at the two ends of one rule —
#: the write door tolerates a NAMESPACED kind (``core:decision``, ``pkg:x:decision``;
#: the segment after the LAST colon is the local name a pack declares), so the
#: reads must tolerate it too. Measured before the mirror (#15179 review, P2): an
#: Event written with ``eventKind='core:decision'`` was table-ENFORCED at the write
#: door and ABSENT from both reads below — two answers about one scope, in one
#: change. The mirror is graded through BOTH ends at once by
#: ``tests/test_15147_event_lifecycle.py::test_the_read_legs_and_the_write_predicate_agree_on_the_kind``,
#: which walks spellings through each, so an edit to either side reds.
#:
#: ⛔ AND THE WHITESPACE HALF WAS WRONG IN THE SAME WAY (#15179 review F3):
#: Cypher's ``trim()`` removes SPACES, while the Python predicate calls
#: ``.strip()``, which removes every whitespace character — so ``'decision\\t'``,
#: ``'\\tdecision\\n'``, ``'decision\\r'`` and a ``\\x0b…\\x0c``-padded kind were
#: TABLE-ENFORCED at the write door and invisible to these reads. Mapping each
#: ASCII whitespace character to a SPACE first and then ``trim()``-ing reproduces
#: ``.strip()`` for every one of them while staying strict about the INTERIOR
#: (``'deci\\tsion'`` still does not match) — measured on 10 spellings at this head,
#: 5 of which the bare ``trim()`` got wrong.
_WS_TO_SPACE = "coalesce(e.eventKind, '')"
for _ch in ("\\t", "\\n", "\\r", "\\f", "\\v"):
    _WS_TO_SPACE = f"replace({_WS_TO_SPACE}, '{_ch}', ' ')"
_KIND_NORMALISED = f"toLower(trim({_WS_TO_SPACE}))"
_DECISION_KIND = (
    f"{_KIND_NORMALISED} = '{DECISION_EVENT_KIND}' "
    f"OR {_KIND_NORMALISED} ENDS WITH ':{DECISION_EVENT_KIND}'"
)

#: The decision half of the read, as ONE Cypher predicate pair.
#:
#: ⛔ ``endedAt`` is absent-or-``null`` in a graph that has never carried it, and
#: an empty string is the projection's other "absent" spelling
#: (``_upsert_event`` writes ``inner.get("startedAt", "")``). ``coalesce(…, '')``
#: collapses both, so the finished test matches :func:`is_decision_finished`
#: exactly — a second spelling of the rule is how the two answers diverge.
_FINISHED = "coalesce(e.endedAt, '') <> ''"
_CONCLUDED = _FINISHED + " AND coalesce(e.outcome, '') <> ''"


def _decision_rows(graph, predicate: str, limit: int) -> list[dict]:
    """Recent decision Events matching ``predicate``, newest first."""
    if not isinstance(limit, int) or limit <= 0:
        return []
    rows = graph.ro_query(
        "MATCH (e:Event) "
        f"WHERE ({_DECISION_KIND}) "
        f"  AND ({predicate}) "
        "RETURN properties(e) ORDER BY e.startedAt DESC LIMIT $lim",
        params={"lim": limit},
    ).result_set
    return [row[0] for row in rows]


#: The STORED half of the decision state table, as ONE read (#15147 S3).
#:
#: ⛔ ``status`` IS PART OF THE READ. A door that merges a delta over
#: ``endedAt``/``outcome`` alone makes the table see ``word=None`` on a node that
#: HAS a word, and refuses the most natural conclude payload with a diagnosis
#: that is simply false. Measured at #15179's review: ``update_knowledge(decision,
#: outcome='opt-b')`` on a concluded decision was REFUSED as "declares
#: `endedAt`/`outcome` but no lifecycle word" — over-block with a wrong diagnosis,
#: on a row the table accepts.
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
    "       head(collect(e.outcome)), head(collect(e.eventKind)), "
    "       head(collect(e.status))")


def stored_event_lifecycle(graph, event_id: object) -> dict | None:
    """The target ``:Event``'s current ``(endedAt, outcome, eventKind, status)``.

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
    return {"endedAt": row[1], "outcome": row[2],
            "eventKind": row[3], "status": row[4]}


def concluded_decisions(graph, *, limit: int = 50) -> list[dict]:
    """Every decision that recorded an OUTCOME — note §8.5's read.

    "We decided something." Returns R iff ``endedAt`` is set **and** R recorded
    an outcome. A record that ended without one — called off (``deprecated``) or
    replaced before concluding (``superseded``) — is EXCLUDED, and the predicate
    keys on the outcome slot, never on the word, because the word cannot tell a
    concluded decision from an open one (both read ``live``).
    """
    return _decision_rows(graph, _CONCLUDED, limit)


def finished_decisions(graph, *, limit: int = 50) -> list[dict]:
    """Every decision whose deliberation ENDED, outcome or not.

    Strictly wider than :func:`concluded_decisions`: this is the read that can
    still answer *"what was called off?"*. It exists so a caller needing the
    ended-without-outcome population does not have to invert the concluded
    predicate by hand (an inversion of a rule is a second spelling of it).
    """
    return _decision_rows(graph, _FINISHED, limit)
