"""#15147 S3 — the decision state table is ENFORCED, not documented.

A decision is an :Event with a lifecycle, and its state is decided by THREE
fields — ``endedAt``, ``outcome`` and the lifecycle ``status`` word. The
authority is ``docs/plans/2026-12-03-decision-process-and-options.md`` §1:

  planned, not opened         endedAt absent  outcome absent   draft
  open                        endedAt absent  outcome absent   live
  concluded                   endedAt set     outcome present  live | superseded
  called off                  endedAt set     outcome absent   deprecated
  replaced before concluding  endedAt set     outcome absent   superseded

⛔ Every combination OUTSIDE that table is REFUSED at the write door, never
classified into a nearby row — a silent classification is how a called-off
decision becomes indistinguishable from an open one. The two consequences the
issue names are read straight off the table: a finished ``live`` decision must
carry an outcome, and a ``deprecated`` record never does.

This file is the table-driven pin: it walks the full cross-product rather than
sampling, so a new word or a new field cannot slip through a gap. It also pins
the two properties that make the table RELIABLE rather than decorative — the
refusal is a real ``ValueError`` naming the table (AX §2/§5), and the write DOOR
(``live.refuse_event_lifecycle_state``) actually consults it for a decision and
does NOT consult it for an ordinary dated fact (a meeting with ``endedAt`` set
and no outcome is a finished occurrence, not a malformed decision).

Runnable URI-less (no graph): every assertion here is over a pure predicate.

  uv run python -m pytest tests/test_15147_decision_state_table.py -q
"""
from __future__ import annotations

import itertools

import pytest

from tortoise.lifecycle_vocabulary import (
    DECISION_OUTCOME_NONE,
    decision_state_violation,
    ended_fields_state,
    is_decision_concluded,
    is_decision_finished,
    names_a_decision,
    read_decision_state,
)
from tortoise.live import refuse_event_lifecycle_state

# ── the six legal ROWS, expanded to EIGHT tuples, as DATA ───────────────────
# ``(word, endedAt, outcome)``. The table has SIX rows (§1) and this set has
# eight ENTRIES, because the two "an outcome present" rows each split into an
# option id and the literal ``none`` — `none` and an option id are the SAME row
# shape (the table's "an option id, or the literal none") — and `outcome` uses a
# sentinel for ABSENT so the cross-product below can be built mechanically.
ABSENT = "<absent>"
_SET = "2026-12-03T10:00:00Z"
_OUTCOME = "opt-42"

LEGAL_ROWS = {
    ("draft", ABSENT, ABSENT),                      # planned, not opened
    ("live", ABSENT, ABSENT),                       # open
    ("live", _SET, _OUTCOME),                       # concluded
    ("live", _SET, DECISION_OUTCOME_NONE),          # concluded, chose nothing
    ("superseded", _SET, _OUTCOME),                 # concluded, then replaced
    ("superseded", _SET, DECISION_OUTCOME_NONE),    # concluded (none), then replaced
    ("deprecated", _SET, ABSENT),                   # called off
    ("superseded", _SET, ABSENT),                   # replaced before concluding
}

#: The ONE accepted undeclared shape: a legacy decision that asserts no state at
#: all. The reversal GRANTS a lifecycle; it does not impose one on records
#: written before it.
LEGAL_UNDECLARED = (None, ABSENT, ABSENT)


def _as_value(sentinel):
    return None if sentinel == ABSENT else sentinel


def _judge(word, ended, outcome):
    return decision_state_violation(
        _as_value(ended), _as_value(outcome), word)


# ── 1. the table, exhaustively ─────────────────────────────────────────────

def test_every_word_x_ended_x_outcome_combination_is_judged():
    """⛔ THE TABLE-DRIVEN PIN: the full cross-product, not a sample.

    Six words (``None`` plus the four plus a word outside the vocabulary) ×
    two ``endedAt`` states × three ``outcome`` states (absent, an option id, the
    literal ``none``) — and the verdict must be legal EXACTLY for the seven
    declared rows plus the one undeclared shape.
    """
    words = (None, "draft", "live", "deprecated", "superseded", "archived")
    ended_states = (ABSENT, _SET)
    outcome_states = (ABSENT, _OUTCOME, DECISION_OUTCOME_NONE)

    accepted: set = set()
    for word, ended, outcome in itertools.product(
            words, ended_states, outcome_states):
        if _judge(word, ended, outcome) is None:
            accepted.add((word, ended, outcome))

    assert accepted == LEGAL_ROWS | {LEGAL_UNDECLARED}, (
        "the table's accepted set moved. If the DESIGN changed, change "
        "docs/plans/2026-12-03-decision-process-and-options.md §1 in the same "
        "change — this test is downstream of that note, never upstream of it. "
        f"unexpected legal: {sorted(accepted - LEGAL_ROWS - {LEGAL_UNDECLARED})} "
        f"unexpected refused: {sorted(LEGAL_ROWS - accepted)}")


def test_the_five_rows_are_individually_legal():
    """Non-vacuity the other way: each named row really is accepted."""
    for word, ended, outcome in sorted(LEGAL_ROWS, key=str):
        assert _judge(word, ended, outcome) is None, (word, ended, outcome)


def test_a_finished_live_decision_must_carry_an_outcome():
    """The issue's named consequence #1, stated on its own.

    Without an outcome a finished ``live`` record is indistinguishable from an
    open one on every field a reader has — which is exactly the ambiguity the
    outcome slot exists to remove.
    """
    fault = _judge("live", _SET, ABSENT)
    assert fault is not None
    assert "outcome" in fault


def test_a_deprecated_record_never_carries_an_outcome():
    """The issue's named consequence #2.

    A call-off that also recorded a winner is refused: it would read as
    "concluded AND called off", and the two answers disagree.
    """
    fault = _judge("deprecated", _SET, _OUTCOME)
    assert fault is not None
    assert "deprecated" in fault
    assert "outcome" in fault


def test_an_ending_without_an_end_time_is_refused():
    for word in ("deprecated", "superseded"):
        assert _judge(word, ABSENT, ABSENT) is not None, word


def test_a_draft_cannot_have_run():
    for outcome in (ABSENT, _OUTCOME, DECISION_OUTCOME_NONE):
        assert _judge("draft", _SET, outcome) is not None


def test_declaring_a_field_without_the_word_is_refused():
    """A concluded record with no word would be served as current by every
    reader that keys on the word (the supersession readers above all)."""
    assert _judge(None, _SET, _OUTCOME) is not None
    assert _judge(None, ABSENT, _OUTCOME) is not None


def test_an_empty_outcome_is_neither_an_id_nor_none():
    """``""`` must not be read as ABSENT by one reader and a VALUE by another."""
    fault = decision_state_violation(_SET, "", "live")
    assert fault is not None
    assert "EMPTY" in fault


def test_a_declared_synonym_is_judged_as_the_word_it_becomes():
    """``archived`` is ``deprecated`` — it is held to that row, not to its own
    spelling. The normalisation happens at the vocabulary door, so the table
    refuses the synonym itself only because it is not one of the four."""
    assert decision_state_violation(_SET, _OUTCOME, "archived") is not None


# ── 2. the reads, which key on the FIELDS and never the word ───────────────

@pytest.mark.parametrize("ended,outcome,expected", [
    (None, None, "planned-or-open"),
    ("", None, "planned-or-open"),
    (_SET, None, "ended-without-outcome"),
    (_SET, _OUTCOME, "concluded"),
    (_SET, DECISION_OUTCOME_NONE, "concluded"),
])
def test_the_field_only_reads(ended, outcome, expected):
    assert ended_fields_state(ended, outcome) == expected


def test_finished_is_the_end_time_and_concluded_is_the_outcome():
    """⛔ Neither is the WORD: a `live` decision may be open OR concluded, so a
    reader that tests the word gets both answers wrong (note §1)."""
    assert not is_decision_finished(None)
    assert is_decision_finished(_SET)
    assert not is_decision_concluded(_SET, None)
    assert is_decision_concluded(_SET, DECISION_OUTCOME_NONE)
    # A `live` record is either; the word cannot tell them apart.
    assert _judge("live", ABSENT, ABSENT) is None
    assert _judge("live", _SET, _OUTCOME) is None


# ── 3. the write door: a real ValueError naming the table ──────────────────

def test_read_decision_state_names_the_table_and_the_repair():
    """AX §2/§5: it refused, exactly what failed, exactly what to do — and every
    legal row is writable, so the third part always exists."""
    with pytest.raises(ValueError) as info:
        read_decision_state(ended_at=_SET, outcome=None, word="live",
                            door="test-door")
    message = str(info.value)
    assert "test-door" in message
    assert "concluded" in message          # what failed, by row name
    assert "deprecated" in message         # the repairs, named
    assert DECISION_OUTCOME_NONE in message
    # …and a legal triple is silent.
    read_decision_state(ended_at=_SET, outcome=_OUTCOME, word="live",
                        door="test-door")


# ── 4. the door itself: Event words are ACCEPTED, the table is consulted ───

def test_the_door_accepts_the_four_words_on_an_event():
    """⛔ THE REVERSAL. Pre-#15147 every one of these raised; each non-``None``
    ``status`` on an :Event was refused outright (#13100)."""
    for word in ("draft", "live", "deprecated", "superseded"):
        for kind in (None, "meeting"):
            refuse_event_lifecycle_state({"status": word}, door="test",
                                         event_kind=kind)


def test_the_door_normalises_a_respelling_and_a_synonym():
    """The Event door routes through the ONE vocabulary door, so it gets the
    same silent normalisation as every other knowledge kind."""
    props = {"status": " LIVE "}
    refuse_event_lifecycle_state(props, door="test", event_kind="meeting")
    assert props["status"] == "live"

    props = {"status": "archived"}
    refuse_event_lifecycle_state(props, door="test", event_kind="meeting")
    assert props["status"] == "deprecated"


def test_the_door_refuses_a_word_outside_the_vocabulary_with_its_repair():
    with pytest.raises(ValueError) as info:
        refuse_event_lifecycle_state({"status": "garbage"}, door="test",
                                     event_kind="meeting")
    assert "lifecycle" in str(info.value)


def test_the_door_refuses_a_position_word_with_the_stage_to_advance():
    with pytest.raises(ValueError) as info:
        refuse_event_lifecycle_state({"status": "in_progress"}, door="test",
                                     event_kind="meeting")
    assert "advance_stage" in str(info.value)


def test_outdated_is_still_refused_on_an_event():
    """The reversal lifted the ``status`` refusal; the RETIRED-WORD half is a
    different contract and is unchanged — ``outdated`` names an ending without
    saying whether anything replaced it."""
    with pytest.raises(ValueError) as info:
        refuse_event_lifecycle_state({"outdated": True}, door="test",
                                     event_kind="meeting")
    assert "outdated" in str(info.value)


def test_status_none_stays_the_clear_route():
    refuse_event_lifecycle_state({"status": None}, door="test",
                                 event_kind="decision")


def test_the_door_enforces_the_table_on_a_decision():
    with pytest.raises(ValueError) as info:
        refuse_event_lifecycle_state(
            {"status": "live", "endedAt": _SET},
            door="test", event_kind="decision")
    assert "outcome" in str(info.value)


def test_the_door_does_not_enforce_the_table_on_an_ordinary_dated_fact():
    """⛔ The table is the DECISION state model. A meeting with ``endedAt`` set
    and no outcome is a finished occurrence, not a malformed decision — and
    refusing it would break every connector/heartbeat event in the graph."""
    refuse_event_lifecycle_state(
        {"status": "live", "endedAt": _SET}, door="test", event_kind="meeting")
    refuse_event_lifecycle_state(
        {"endedAt": _SET}, door="test", event_kind="github.issue.closed")


def test_the_door_reads_the_STORED_half_of_the_triple():
    """A delta write is judged against the node it lands on — the merge a
    ``SET n += $props`` performs. Without ``stored`` the door would see a
    ``deprecated`` with no outcome and wrongly call it legal on a decision that
    already recorded a winner."""
    with pytest.raises(ValueError):
        refuse_event_lifecycle_state(
            {"status": "deprecated"}, door="test", event_kind="decision",
            stored={"eventKind": "decision", "endedAt": _SET,
                    "outcome": _OUTCOME})
    # The same delta IS legal when nothing had concluded.
    refuse_event_lifecycle_state(
        {"status": "deprecated"}, door="test",
        stored={"eventKind": "decision", "endedAt": _SET})


def test_the_stored_kind_selects_the_table_when_the_map_omits_it():
    """A restatus payload carries only ``state``, so the kind must come from the
    node — otherwise the table is silently skipped on exactly the update shape
    the supersession writer uses."""
    with pytest.raises(ValueError):
        refuse_event_lifecycle_state(
            {"status": "deprecated"}, door="test",
            stored={"eventKind": "decision", "endedAt": _SET,
                    "outcome": _OUTCOME})


@pytest.mark.parametrize("kind,expected", [
    ("decision", True), ("Decision", True), (" DECISION ", True),
    ("core:decision", True), ("pkg:x:decision", True),
    ("meeting", False), ("decisions", False), (None, False), (7, False),
])
def test_which_kinds_the_table_governs(kind, expected):
    assert names_a_decision(kind) is expected
