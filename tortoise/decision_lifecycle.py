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
]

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
    rows = graph.query(
        "MATCH (e:Event) "
        f"WHERE toLower(trim(coalesce(e.eventKind, ''))) = '{DECISION_EVENT_KIND}' "
        f"  AND ({predicate}) "
        "RETURN properties(e) ORDER BY e.startedAt DESC LIMIT $lim",
        params={"lim": limit},
    ).result_set
    return [row[0] for row in rows]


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
