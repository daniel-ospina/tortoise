"""#15147 S3 / #15195 — the decision state table is ENFORCED, not documented.

A decision is an :Event with a lifecycle, and its state is decided by TWO fields —
``endedAt`` and the lifecycle ``status`` word — plus its **selection**, which is
the ``selectedIn`` edges it carries (``ONTOLOGY.md``, *the decision state table*):

  planned, not opened         endedAt absent   draft
  open                        endedAt absent   live
  concluded                   endedAt set      live, selection = 0..n edges
  called off                  endedAt set      deprecated
  replaced before concluding  endedAt set      superseded

⛔ Every combination OUTSIDE that table is REFUSED at the write door, never
classified into a nearby row — a silent classification is how a called-off
decision becomes indistinguishable from an open one.

⛔ WHAT the selection was is not a field. ``#15195`` removed the single-valued
``outcome`` string because it could not express a decision that ratified more than
one option, and it carried three facts at once (concluded? which? none?). "Chose
nothing" is now ZERO selection edges, and "chose three" is three of them; both are
ordinary records. This file pins the lifecycle table (pure, URI-less) and the
selection rules at the door (graph-backed).

  uv run python -m pytest tests/test_15147_decision_state_table.py -q
"""
from __future__ import annotations

import itertools

import pytest

from tortoise.lifecycle_vocabulary import (
    decision_state_violation,
    ended_fields_state,
    is_decision_concluded,
    is_decision_finished,
    names_a_decision,
    read_decision_state,
)
from tortoise.live import refuse_event_lifecycle_state

# ── the four legal ROWS, as DATA ────────────────────────────────────────────
# ``(word, endedAt)``. Enumerated rather than sampled, so a new word cannot slip
# through a gap: the cross-product below walks every combination.
_ABSENT = object()          # "the field is not declared"
_SET = "2026-12-08T00:00:00Z"

LEGAL_ROWS = {
    ("draft", _ABSENT),                 # planned, not opened
    ("live", _ABSENT),                  # open
    ("live", _SET),                     # concluded (selection = its edges)
    ("deprecated", _SET),               # called off
    ("superseded", _SET),               # replaced before or after concluding
}

WORDS = ("draft", "live", "deprecated", "superseded")
ENDED_STATES = (_ABSENT, _SET)


def _as_value(sentinel):
    return None if sentinel is _ABSENT else sentinel


def _judge(word, ended):
    """The pure predicate: ``None`` when legal, else the fault sentence."""
    return decision_state_violation(_as_value(ended), word)


# ══════════════════════════════════════════════════════════════════════════
# The table, as a full cross-product
# ══════════════════════════════════════════════════════════════════════════


def test_the_legal_rows_are_exactly_the_cross_product_minus_the_illegal_ones():
    """Enumerated, not sampled: every word × endedAt is judged.

    ⛔ The vacuity guard: a table that returned ``None`` for everything would pass
    every "legal rows are legal" assertion, so this test asserts BOTH sides and
    requires the accepted set to be non-empty AND non-total.
    """
    accepted = set()
    for word, ended in itertools.product(WORDS, ENDED_STATES):
        if _judge(word, ended) is None:
            accepted.add((word, ended))
    assert accepted, "no combination is legal — the predicate is vacuous"
    assert accepted != set(itertools.product(WORDS, ENDED_STATES)), (
        "EVERY combination is legal — the table is not enforced at all")
    assert accepted == LEGAL_ROWS, (
        f"the accepted set moved: {sorted(accepted, key=str)}")


def test_the_five_rows_are_individually_legal():
    for word, ended in sorted(LEGAL_ROWS, key=str):
        assert _judge(word, ended) is None, (word, ended)


@pytest.mark.parametrize("word", ["deprecated", "superseded"])
def test_an_ending_without_an_end_time_is_refused(word):
    """A FINAL word with no `endedAt` reads as a live record with a dead word."""
    fault = _judge(word, _ABSENT)
    assert fault is not None
    assert "endedAt" in fault


@pytest.mark.parametrize("ended", ENDED_STATES)
def test_a_draft_cannot_have_run(ended):
    """`draft` means planned and NOT OPENED, so it may carry no `endedAt`."""
    if ended is _ABSENT:
        assert _judge("draft", ended) is None
    else:
        assert _judge("draft", ended) is not None


def test_a_live_decision_is_open_or_concluded_and_both_are_legal():
    """⛔ The word cannot tell them apart — so it must allow both.

    This is the property the `outcome` field existed to disambiguate; with the
    selection in edges, the disambiguation is the edge count, not the table.
    """
    assert _judge("live", _ABSENT) is None
    assert _judge("live", _SET) is None


def test_declaring_an_end_without_the_word_is_refused():
    """A record cannot end while saying nothing about how it ended."""
    fault = decision_state_violation(_SET, None)
    assert fault is not None
    assert "lifecycle word" in fault


def test_a_word_outside_the_four_is_refused_by_this_predicate_too():
    """A door that skipped the vocabulary read cannot defeat the table."""
    assert decision_state_violation(None, "archived") is not None
    assert decision_state_violation(None, "nonsense") is not None


# ══════════════════════════════════════════════════════════════════════════
# The FIELD-ONLY reads (no word, no graph)
# ══════════════════════════════════════════════════════════════════════════


def test_finished_is_the_end_time_and_concluded_is_the_selection():
    """The two reads the model defines, and they are DIFFERENT questions.

    ⛔ `finished` must not consult a selection and `concluded` must not be
    answerable without one: flattening them is how "called off" becomes
    indistinguishable from "we decided".
    """
    assert is_decision_finished(_SET) is True
    assert is_decision_finished(None) is False
    # finished says nothing about choosing
    assert is_decision_concluded(_SET, 0) is False
    assert is_decision_concluded(_SET, 3) is True
    # not finished is never concluded, however many edges claim otherwise
    assert is_decision_concluded(None, 3) is False


def test_the_field_only_state_names_both_shapes():
    assert ended_fields_state(None) == "planned-or-open"
    assert ended_fields_state(_SET) == "ended"


def test_names_a_decision_tolerates_namespaces_and_case():
    assert names_a_decision("decision") is True
    assert names_a_decision("core:decision") is True
    assert names_a_decision("  Decision ") is True
    assert names_a_decision("meeting") is False
    assert names_a_decision(None) is False


# ══════════════════════════════════════════════════════════════════════════
# The refusal, and the DOOR that consults it
# ══════════════════════════════════════════════════════════════════════════


def test_read_decision_state_names_the_table_and_the_repair():
    """AX §2: a refusal carries the repair, and the repair is the table."""
    with pytest.raises(ValueError) as excinfo:
        read_decision_state(ended_at=_SET, word="draft", door="a-test-door")
    message = str(excinfo.value)
    assert "a-test-door" in message, message          # names the surface
    assert "endedAt" in message, message              # names what failed
    assert "planned" in message and "open" in message, message   # the repair
    assert "selectedIn" in message, message           # where the selection lives


def test_the_door_refuses_an_illegal_decision_and_accepts_a_legal_one():
    """The write DOOR consults the table — a predicate nothing calls is decoration."""
    with pytest.raises(ValueError):
        refuse_event_lifecycle_state(
            {"endedAt": _SET}, door="a-test-door", event_kind="decision")
    # the same shape with the word its row names is accepted
    refuse_event_lifecycle_state(
        {"endedAt": _SET, "status": "live"}, door="a-test-door",
        event_kind="decision")


def test_a_ORDINARY_ended_fact_is_not_held_to_the_decision_table():
    """A meeting that ended is a finished occurrence, not a malformed decision.

    ⛔ The scope test: a door that applied the decision table to every Event
    would refuse `endedAt` on anything without a decision word.
    """
    refuse_event_lifecycle_state(
        {"endedAt": _SET}, door="a-test-door", event_kind="meeting")


def test_a_decision_that_already_selected_cannot_be_called_off():
    """⛔ The rule the TABLE cannot express, because a selection is EDGES.

    A called-off decision is `deprecated` + `endedAt` — a legal row — so only the
    selection count separates "we chose and then called it off" (impossible
    without retracting the choice) from "we called off an open deliberation".
    """
    with pytest.raises(ValueError) as excinfo:
        refuse_event_lifecycle_state(
            {"status": "deprecated"}, door="a-test-door",
            event_kind="decision",
            stored={"endedAt": _SET, "status": "live"}, selected_count=2)
    message = str(excinfo.value)
    assert "SELECTED" in message, message
    assert "retract" in message.lower(), message   # the repair is performable
    # …and the same write passes once the selection is gone
    refuse_event_lifecycle_state(
        {"status": "deprecated"}, door="a-test-door", event_kind="decision",
        stored={"endedAt": _SET, "status": "live"}, selected_count=0)


# ══════════════════════════════════════════════════════════════════════════
# The migration off the removed `outcome` field
# ══════════════════════════════════════════════════════════════════════════


def test_the_migration_plans_an_edge_only_for_a_recorded_selection():
    """⛔ Which rows migrate, which are reported — the pure half of the script.

    `"none"` is "concluded without choosing", so it earns NO edge; a record with
    an option but no `endedAt` is REPORTED rather than given an invented date; a
    `deprecated` record is REPORTED because recording a selection is what makes it
    one the write door refuses to call off; and a `superseded` one MIGRATES — the
    same door keeps a superseded decision's selection, so there is nothing to
    refuse. A row whose `(endedAt, status)` has NO legal row in the table (a
    word-less record that declares `endedAt`, a `draft` that ran) is REPORTED too:
    every door refuses it as it stands. A row that is not a decision `:Event` is
    OUT OF SCOPE: counted and named, never planned for a write (and never in the
    by-design bucket, which means "complete as it stands").
    """
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "tools" / \
        "migrate_outcome_to_selected.py"
    spec = importlib.util.spec_from_file_location("migrate_outcome", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    rows = [
        ("d1", "opt-a", "2026-01-01T00:00:00Z", "decision", "live"),   # migrate
        ("d2", "none", "2026-01-01T00:00:00Z", "decision", "live"),    # chose nothing
        ("d3", "opt-b", None, "decision", "live"),                     # no date: report
        ("m1", "opt-c", "2026-01-01T00:00:00Z", "meeting", "live"),    # not a decision
        # called off already: a selection would make it a row the door REFUSES
        ("d4", "opt-d", "2026-01-01T00:00:00Z", "decision", "deprecated"),
        # replaced, which KEEPS the choice — so it migrates like any other
        ("d5", "opt-e", "2026-01-01T00:00:00Z", "decision", "superseded"),
        # no legal lifecycle row: a word-less record that declares `endedAt`
        ("d6", "opt-f", "2026-01-01T00:00:00Z", "decision", None),
        # …and a `draft` that ran
        ("d7", "opt-g", "2026-01-01T00:00:00Z", "decision", "draft"),
    ]
    migrate, report = module._plan(rows)

    assert migrate == [("d1", "opt-a"), ("d5", "opt-e")], migrate
    assert {row[0]: row[4] for row in report} == {
        "d2": module._BY_DESIGN,
        "d3": module._NEEDS_CALLER,
        "m1": module._OUT_OF_SCOPE,
        "d4": module._NEEDS_CALLER,
        "d6": module._NEEDS_CALLER,
        "d7": module._NEEDS_CALLER,
    }, report
    assert not ({row[0] for row in report} & {did for did, _ in migrate}), (
        "a row cannot be both migrated and reported")
