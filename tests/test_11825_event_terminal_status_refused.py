"""#11825 → #13100 → #15147 — an `:Event`'s lifecycle: refused, then GIVEN BACK.

THIS FILE HAS PINNED A REVERSAL TWICE, AND THE HISTORY IS THE POINT.

**#11825 measured the half-state.** At its head, on three doors:

```
update_knowledge(<event>, status='superseded')                     -> ACCEPTED
create_entity('event', …, status='superseded')                  -> ACCEPTED
create_event(…, status='superseded')                            -> ACCEPTED
EventAPI.add_event(id, kind, status='superseded')               -> ACCEPTED
EventAPI.add_event(id, kind, outdated=True)                     -> ACCEPTED
```

and the stored state was then **half-believed**: `ep.py` strips a terminal node from
every factor label-blindly (``status in TERMINAL_EXCLUDED_STATUSES or bool(outdated)``),
while no retrieval leg filters an ``:Event`` (``search_engine._STATUS_FILTERED_LABELS``
omitted it). A node dead to belief and live to every read. #11825 refused the
**terminal** half of the vocabulary and left a non-terminal ``status`` riding the prop
lane, because ``_promote_incident_operators`` read it as the live/draft gate
(#7853/#10828).

**#13100 (S7, the approved model §8) retired the key outright** — *a thing that has not
happened yet is not an event — it is a plan* — so the whole declaration was refused
before any write, and the suppression was re-homed onto the plan's position
(``live.endpoint_permits_operator_promotion``, pinned by
``tests/test_13100_planned_occurrences.py``). That is the boundary the first two
revisions of this file pinned.

⛔ **#15147 / 2026-12-03 REVERSED #13100 (owner ruling).** A deliberation is ONE record
whose pre-open, open, concluded and called-off states must read through the SAME id —
the shipped plan+event pair split it at exactly the state that matters — so an `:Event`
now carries the same four-word lifecycle every knowledge kind does. Two `OVERRIDES`
lines carry the departure, on #15147 and on #13100:

* **OVERRIDES:** *"an `:Event` carries no lifecycle at all" (#13100 / design §8)* — an
  `:Event` accepts `draft` / `live` / `deprecated` / `superseded`, because a decision's
  whole point is that those four states must be readable off one id.
* **OVERRIDES:** *"a dated fact is corrected by a later fact, never by a status flip on
  an earlier one" — reversed only for SUPERSESSION* — the earlier decision event is
  written `superseded` (and `endedAt`, if it had not ended) so a replaced decision is
  findable AS replaced. Editing an event's content or times is ordinary knowledge
  correction and never changes its `status` (#15688).

**WHAT THIS FILE NOW PINS — five axes, none of them a vocabulary re-statement:**

1. **the `outdated` half is UNCHANGED.** `outdated=True` on an `:Event` is still refused
   (it names an ending without saying whether anything replaced it), and a non-boolean
   `outdated` is still refused rather than half-read. This is what the file was, minus
   the part the reversal lifted — and the reason the guard did not simply disappear.
2. **the KEY-rendering axis is UNCHANGED.** A `str`-subclass key, a `bytes` key, or an
   aliased key that RENDERS as `status`/`outdated` cannot smuggle a value past the
   guard, and every declaration in a map is judged rather than the last. Every test
   that used `superseded`/`deprecated`/`archived`/`retracted` merely as the TRIGGER for
   "this write is refused" now uses `outdated` — still refused, still a word the read
   layers would honour — so the shape it was really about is unchanged.
3. **the vocabulary is the ONE vocabulary door.** An `:Event` goes through
   `lifecycle_vocabulary.read_caller_status`, so `'LIVE'` and `archived` land silently
   (as `live` / `deprecated`), `outdated` is refused with BOTH repairs named, and a
   position word is refused with the stage to advance.
4. **the DECISION STATE TABLE at the doors and at bundle Phase 1.** For
   `eventKind: decision` the `(status, endedAt)` pair must be one of the five rows —
   `draft`+nothing, `live`+nothing, `live`+endedAt, `deprecated`+endedAt and
   `superseded`+endedAt — and `sdk._validate_bundle` refuses the same thing the door
   refuses, at Phase 1, so `ingest` cannot half-commit a bundle it would then raise on.
   ⛔ `outcome` is RETIRED (#15195): a decision's SELECTION is its `selectedIn` edges,
   so *concluded* is `endedAt` + zero or more selection edges. "Called off a decision
   that already chose" is the one row this file's Phase-1 test does NOT ask about: the
   count lives on EDGES, an `entities[]` item carries none, and Phase 1 would have to
   read the bundle's `connections` — ⚠️ and that leg is where the hole is today: a
   bundle can declare the decision `deprecated` AND a `selectedIn` connection, and
   `ingest` writes it through the raw projection primitive, reaching the state the
   doors refuse (measured, filed as #15608). Do not read this file as claiming Phase 1
   is complete.
   `tests/test_15147_decision_state_table.py` pins the pure predicate and every row;
   this file pins the DOORS.
5. **no over-block.** A `:Point` / `:Subject` / `:Object` still takes a terminal status,
   `status=None` still CLEARS (the legacy repair route), and an ordinary dated fact is
   left alone — the table is the DECISION model, not a rule for every Event. That last
   one is pinned in `tests/test_15147_decision_state_table.py`
   (`test_a_ORDINARY_ended_fact_is_not_held_to_the_decision_table`, which is the
   stronger shape: `endedAt` with NO word, where this file's deleted control used a
   legal row and would have stayed green under a table that leaked onto every Event).

⛔ Every refusal test here goes RED if the guard is removed: the write is ACCEPTED at the
parent head. The tests that flipped under #15147 (a lifecycle word on an Event is now
ACCEPTED) are marked `⛔ FLIPPED` in their docstring so the next reader can see that the
assertion reversed rather than eroded.

Runnable (URI-less embedded), or through the lane container:

  TORTOISE_TEST_CARVE_OUT=1 .venv/bin/python -m pytest \
      tests/test_11825_event_terminal_status_refused.py -q
  uv run python tools/test_lane.py run -- tests/test_11825_event_terminal_status_refused.py -v
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import tortoise.lifecycle_vocabulary as lifecycle_vocabulary
from tortoise.api import EventAPI
from tortoise.live import (
    EPISTEMIC_LABELS,
    STATUS_CARRYING_EPISTEMIC_LABELS,
    TERMINAL_EXCLUDED_STATUSES,
    refuse_event_lifecycle_state,
    status_as_reported,
)
from tortoise.log import EventLog
from tortoise.sdk import POINT_STATUS_VALUES, TortoiseSDK

#: ANY refusal answers "can this key smuggle a state word past the guard?".
#:
#: Six guards can be the one that fires, in an order the production code owns:
#:
#: * `status … was refused` — the ONE vocabulary door
#:   (`lifecycle_vocabulary.read_caller_status`), which since #15147 the `:Event`
#:   arm delegates to. A word outside the four, a retired word, a position word,
#:   a non-string: all of them come out here;
#: * `not writable on an :Event` — the `outdated=True` arm, unchanged by #15147;
#: * `not a legal value on an :Event` — the non-boolean `outdated` arm;
#: * `not an exact `str`` — `EventAPI`'s KEY-TYPE guard (main's #12106/#12133),
#:   deliberately STRICTER and firing before the `:Event` arm;
#: * `CONFLICTING status write` — `_sanitize_props`'s doubled-field refusal
#:   (#13065 review finding 3), which fires at the payload boundary when two keys
#:   in ONE call render as the same word and ask for different ones; a `str`
#:   subclass whose content and `__str__` differ is exactly that shape.
#: * `decision state refused` — the #15147 state table, reached through the same
#:   predicate (a `(status, endedAt)` pair with no row).
#:
#: All of them are correct answers to the question these tests ask, and none may be
#: weakened: the assertion is the STATE (nothing stored, nothing journalled), so
#: the pattern accepts any of them and the ordering is the production code's to
#: decide — another wording is a matter of adding it here, not of relaxing the
#: state assertion.
#:
#: ⛔ Deliberately NOT a member: the CALLED-OFF arm (`live.py`, "this decision
#: already SELECTED … cannot be CALLED OFF"). It is a real refusal from the same
#: predicate, but it needs a `selectedIn` edge and none of the fixtures here carry
#: one, so adding it to the pattern would widen 20-odd assertions to accept a
#: refusal none of them was written for. The two tests that CAN reach it match its
#: text directly.
_EITHER_REFUSAL = (
    r"(status .{0,120}was refused"
    r"|not writable on an :Event"
    r"|not a legal value on an :Event"
    r"|not an exact `str`"
    r"|CONFLICTING status write"
    r"|server-managed lifecycle flag"
    r"|decision state refused)"
)

#: The FOUR lifecycle words, which #15147 makes WRITABLE on an `:Event`.
#:
#: Kept as a named tuple (rather than inline tuples) so the reopening is one diff
#: line, and so a future relaxation has to face every door that parametrizes it.
_LIFECYCLE_WORDS = ("draft", "live", "deprecated", "superseded")

#: The words that are STILL refused at the Event door, one per refusal CLASS, so a
#: parametrized id list is stable and each row exercises a different arm.
#:
#: ⛔ `outdated` is the load-bearing member. It is the READ vocabulary's terminal
#: word (`TERMINAL_EXCLUDED_STATUSES` — still a member) and it is NOT writable, so
#: the net stays wider than the door (#2977). That is exactly what makes it a
#: faithful stand-in for the `superseded`/`deprecated`/`archived`/`retracted`
#: triggers the #11825/#13100 revisions of this file used: the write is still
#: refused, still before any write, and the value is still one EP and the retrieval
#: legs would honour if it ever landed. `scheduled` / `garbage` are not lifecycle
#: words at all; `completed` is a POSITION word (refused with the stage to advance).
_REFUSED_WORDS = ("outdated", "scheduled", "completed", "garbage")


@pytest.fixture()
def sdk():
    root = tempfile.mkdtemp(prefix="tortoise_11825_")
    db = os.path.join(root, "t.db")
    log = os.path.join(root, "events.jsonl")
    client = TortoiseSDK(db, event_log_path=log)
    client._test_root = root  # for teardown
    client._test_log = log
    try:
        yield client
    finally:
        client.close()
        shutil.rmtree(root, ignore_errors=True)


def _event(sdk, name="DeployFailed", **props):
    node = sdk.create_entity("event", name, eventKind="deployment", **props)["node"]
    return node.get("eventId") or node.get("id")


def _decision(sdk, name="ChooseHost", **props):
    """A `decision` Event — the kind the #15147 state TABLE governs."""
    props.setdefault("eventKind", "decision")
    node = sdk.create_entity("event", name, **props)["node"]
    return node.get("eventId") or node.get("id")


def _journal_lines(path):
    """Every record written to ``path`` so far (empty when it does not exist)."""
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [line for line in fh.read().splitlines() if line.strip()]


def _legacy_status(sdk, eid, word):
    """Put a status on an Event BELOW the doors — a legacy/out-of-tree row.

    The reader net stays wider than the write door (#2977): rows written before
    #15147 (or by raw Cypher) still carry words no door mints any more —
    ``archived``, ``retracted``, ``outdated`` — and the guards must still answer
    correctly about a row that already carries one, so the fixtures for those
    tests need a write the doors cannot be used for.
    """
    sdk._get_proj().g.query(
        "MATCH (e:Event {eventId:$e}) SET e.status=$st",
        params={"e": eid, "st": word})


def _props(sdk, eid):
    rows = sdk._get_proj().g.query(
        "MATCH (e:Event {eventId:$e}) RETURN properties(e)",
        params={"e": eid},
    ).result_set
    assert rows, f"no :Event with eventId={eid!r}"
    return rows[0][0]


# ── The predicate itself ────────────────────────────────────────────────────


class TestTheRefusalPredicate:
    def test_the_word_decision_is_DELEGATED_to_the_one_vocabulary_door(self, monkeypatch):
        """The rule is DELEGATED, not re-spelled in `live` or here.

        Under #13100 this test patched ``TERMINAL_EXCLUDED_STATUSES`` and asserted
        the door FOLLOWED the read vocabulary: the guard's promise was that a new
        terminal word needs no edit in two places. #15147 moves the declaration the
        door follows — the four words live in
        ``lifecycle_vocabulary.LIFECYCLE_STATUS_SET``, and
        ``refuse_event_lifecycle_state`` delegates its WORD arm to
        :func:`read_caller_status` — so a fifth word must be accepted by the Event
        door the moment it is declared there, with no edit in ``tortoise/live.py``.

        (The #11825-era version compared ``set(_TERMINAL)`` to the set it was
        derived from, which could never fail. Review cycle 1, P3.)
        """
        # …the four declared words are accepted through the predicate…
        for value in _LIFECYCLE_WORDS:
            refuse_event_lifecycle_state({"status": value}, door="test",
                                         event_kind="deployment")
        # …a word ADDED to the ONE declaration is accepted with no edit in `live`…
        monkeypatch.setattr(
            lifecycle_vocabulary, "LIFECYCLE_STATUS_SET",
            lifecycle_vocabulary.LIFECYCLE_STATUS_SET | {"novel_lifecycle"})
        refuse_event_lifecycle_state({"status": "novel_lifecycle"}, door="test",
                                     event_kind="deployment")
        # …and a word OUTSIDE the declaration is still refused, by name.
        with pytest.raises(ValueError, match="was refused"):
            refuse_event_lifecycle_state({"status": "garbage"}, door="test",
                                         event_kind="deployment")

    def test_an_event_now_DECLARES_the_status_family(self):
        """⛔ #15147 reverses the DECLARATION, not only the write door.

        #13100 kept `:Event` OUT of `STATUS_CARRYING_EPISTEMIC_LABELS`, so an
        Event with no status rendered ``""`` — "this layer exposes no status".
        The reversal puts it IN: an ABSENT status on an Event now READS ``live``,
        exactly as on a Point, because the layer genuinely exposes the family now
        (design note §1.1). Without this pin the guard's relaxation reads as a
        write-only exception and a future reader would "restore" the carve-out.

        (This test was ``test_it_does_not_invent_an_event_status_family`` under
        #13100 — same door, opposite declaration.)
        """
        assert "Event" in STATUS_CARRYING_EPISTEMIC_LABELS
        assert set(EPISTEMIC_LABELS) == set(STATUS_CARRYING_EPISTEMIC_LABELS)
        # An ABSENT status on an Event reads `live` — the same answer as every
        # other knowledge kind, and the same answer an unnamed label gives.
        assert status_as_reported(None, label="Event") == "live"
        assert status_as_reported(None) == "live"
        # A stored word is echoed unchanged, whatever its spelling.
        assert status_as_reported("live", label="Event") == "live"
        assert status_as_reported("deprecated", label="Event") == "deprecated"

    @pytest.mark.parametrize("value", _LIFECYCLE_WORDS)
    def test_the_four_lifecycle_words_are_accepted_by_the_predicate(self, value):
        """⛔ THE REVERSAL. Every one of these was REFUSED at #13100's head.

        Kept as a parametrization for the same reason the old refusal tuple was:
        the reopening is visible in the diff one word at a time, so relaxing the
        rule again would have to face all four at the predicate, at Phase 1 and at
        the five doors.
        """
        refuse_event_lifecycle_state({"status": value}, door="test",
                                     event_kind="deployment")

    @pytest.mark.parametrize("caller,stored", [
        ("LIVE", "live"),
        (" Live ", "live"),
        ("Archived", "deprecated"),
        ("archived", "deprecated"),
        ("retracted", "deprecated"),
    ])
    def test_the_event_door_reuses_the_ONE_vocabulary_door(self, caller, stored):
        """A re-spelling and a declared synonym land SILENTLY, as on any kind.

        #15147's word arm delegates to ``lifecycle_vocabulary.read_caller_status``
        rather than re-spelling the four words in ``live.py``, so an Event gets
        the same normalisation every other knowledge kind gets — and the map is
        REWRITTEN to the canonical word, so the node and the journal agree and no
        reader has to normalise case at read time.
        """
        props = {"status": caller}
        refuse_event_lifecycle_state(props, door="test",
                                     event_kind="deployment")
        assert props["status"] == stored

    @pytest.mark.parametrize("value", _REFUSED_WORDS)
    def test_a_word_outside_the_four_is_refused_by_the_predicate(self, value):
        """The other half of the reversal: the door is not a free pass.

        ``outdated`` is the retired word (both repairs named), ``scheduled`` and
        ``garbage`` are not lifecycle words at all, ``completed`` is a POSITION
        word. All four were refused at #13100 too — this pins that the widening
        stopped at the closed set rather than at "any string".
        """
        with pytest.raises(ValueError, match="was refused"):
            refuse_event_lifecycle_state({"status": value}, door="test",
                                         event_kind="deployment")

    def test_a_position_word_is_refused_with_the_STAGE_to_advance(self):
        """AX rule 2's third part: the refusal must be performable.

        ``in_progress`` names a place in a pipeline, not a lifecycle state, so the
        repair is the stage to advance — not "pass a lifecycle word" alone.
        """
        with pytest.raises(ValueError, match="advance_stage"):
            refuse_event_lifecycle_state({"status": "in_progress"}, door="test",
                                         event_kind="deployment")

    def test_outdated_is_refused_with_BOTH_repairs_named(self):
        """`outdated` says *ended* and not *what replaced it* — never picked for
        the caller (AX §2). Both writable endings are named, and the successor
        route with them."""
        with pytest.raises(ValueError) as info:
            refuse_event_lifecycle_state({"status": "outdated"}, door="test",
                                         event_kind="deployment")
        message = str(info.value)
        assert "`deprecated`" in message, message
        assert "`superseded`" in message, message
        assert "supersededBy" in message, message

    def test_only_a_clear_and_an_absent_key_ride_through(self):
        # a clear (the legacy repair route) and an absent key are both fine
        refuse_event_lifecycle_state({"status": None}, door="test",
                                     event_kind="deployment")
        refuse_event_lifecycle_state({}, door="test")
        # `outdated=False` is not a terminal marker; `ep.py` reads truthiness
        refuse_event_lifecycle_state({"outdated": False}, door="test")

    def test_the_outdated_flag_is_refused_by_the_same_predicate(self):
        """The vocabulary's OTHER terminal marker — `ep.py` honours it identically.

        ⛔ UNCHANGED by #15147: the reversal lifted the `status` refusal, not this
        one. `outdated` names an ending without saying whether anything replaced
        it, so the write door cannot know which of the two words was meant.
        """
        with pytest.raises(ValueError, match="not writable on an :Event"):
            refuse_event_lifecycle_state({"outdated": True}, door="test")

    @pytest.mark.parametrize("value", ["", 0, 0.0, 1, "true", "false"])
    def test_a_non_boolean_outdated_is_refused_not_half_read(self, value):
        """Review cycle 1, P1 — the two predicates disagree about these values.

        The Cypher terminal predicate negates ``coalesce(outdated,false) = false``
        (so ``''``/``0``/``0.0`` are TERMINAL) while `is_terminal_status` reads
        them by truthiness (LIVE). A truthiness-only gate therefore let a value
        through that one half of the system called terminal — through the one
        door that has no `_sanitize_props`. ``outdated`` is contractually a
        boolean, so a non-boolean is refused rather than half-read. Unchanged by
        #15147.
        """
        with pytest.raises(ValueError, match="not a legal value on an :Event"):
            refuse_event_lifecycle_state({"outdated": value}, door="test")


# ── T3: both create doors ───────────────────────────────────────────────────


class TestTheCreateDoors:
    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_create_entity_refuses_a_terminal_status(self, sdk, status):
        """A refused word never mints a node. `outdated` is still TERMINAL in the
        READ vocabulary (`TERMINAL_EXCLUDED_STATUSES`) while no door can write
        it — the net stays wider than the door (#2977), which is what makes it a
        faithful stand-in for the `superseded` trigger this test used before
        #15147 made the four lifecycle words writable."""
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.create_entity("event", f"E-{status}", eventKind="deployment",
                              status=status)
        # T6: refused BEFORE any write — nothing was minted, nothing journalled
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {name:$n}) RETURN count(e)",
            params={"n": f"E-{status}"},
        ).result_set[0][0]
        assert _journal_lines(sdk._test_log) == []

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_create_event_alias_refuses_too(self, sdk, status):
        """`create_event` relays through `create_entity(type='event')` — one guard."""
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk._create_event(f"Alias-{status}", "deployment", status=status)

    def test_create_refuses_the_outdated_flag(self, sdk):
        with pytest.raises(ValueError, match=":Event"):
            sdk.create_entity("event", "Flagged", eventKind="deployment",
                              outdated=True)

    @pytest.mark.parametrize("status", _LIFECYCLE_WORDS)
    def test_a_lifecycle_word_is_ACCEPTED_at_the_create_door(self, sdk, status):
        """⛔ FLIPPED under #15147 (was `test_a_non_terminal_status_is_refused_at_
        the_create_door`).

        #13100 refused every word here; #15147 reverses that, so the SAME
        assertion now runs the other way: the write is accepted AND the word
        reaches the node. The old parametrization mixed accepted and refused
        words (`draft`/`live` vs `scheduled`/`completed`); the refused half lives
        in `test_create_entity_refuses_a_terminal_status` above.

        Asserting the STORED word (not merely "no exception") is the point: a
        door that accepted and dropped the value is the half-honoured shape
        #11825 itself records.
        """
        eid = _event(sdk, name=f"Ok-{status}", status=status)
        assert _props(sdk, eid)["status"] == status

    def test_the_fourth_word_is_the_synonym_the_door_stores(self, sdk):
        """A declared synonym is written CANONICAL at the door, not at read time.

        `archived` / `retracted` mean *ended, and nothing replaced it* — i.e.
        `deprecated` — so the node keeps `deprecated` and the journal agrees.
        """
        eid = _event(sdk, name="Synonym", status="archived")
        assert _props(sdk, eid)["status"] == "deprecated"
        eid = _event(sdk, name="Respelled", status="LIVE")
        assert _props(sdk, eid)["status"] == "live"

    def test_a_decision_is_born_draft(self, sdk):
        """#15147 row 1 — *planned, not opened*: `draft`, no `endedAt`, and (since
        #15195 retired the field) no `outcome` either. This is the row that
        replaces the retired plan+event pair."""
        eid = _decision(sdk, name="Decision-planned", status="draft")
        stored = _props(sdk, eid)
        assert stored["status"] == "draft"
        assert "endedAt" not in stored and "outcome" not in stored

    def test_a_decision_CREATED_in_a_rowless_state_is_refused(self, sdk):
        """The CREATE door consults the state table — and refuses before any write.

        `superseded` is a FINAL word, so it must carry an `endedAt`; a create
        supplies the word and no `endedAt`, so the `(status, endedAt)` pair has no
        row. What this pins is the ARM, not the words: `create_entity(type='event')`
        must reach `refuse_event_lifecycle_state`, and it must refuse BEFORE
        anything is minted or journalled — the property every other refusal test
        here pins.
        (Before #15195 this case was `live`+`endedAt` with no `outcome`; that
        shape is the legal CONCLUDED row now, so the row-less fixture moved.)
        """
        with pytest.raises(ValueError, match="FINAL word"):
            _decision(sdk, name="Decision-rowless", status="superseded")
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {name:'Decision-rowless'}) RETURN count(e)",
        ).result_set[0][0]
        assert _journal_lines(sdk._test_log) == []

    def test_the_outdated_flag_is_still_refused_on_a_DECISION(self, sdk):
        """⛔ The `outdated` half survives the reversal, and the DECISION kind is
        no exception: the table gives the word no row either, so both arms refuse
        it — `outdated` is neither a lifecycle word nor a shortcut to
        `deprecated`/`superseded`."""
        with pytest.raises(ValueError, match="not writable on an :Event"):
            sdk.create_entity("event", "Decision-flag", eventKind="decision",
                              outdated=True)
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {name:'Decision-flag'}) RETURN count(e)",
        ).result_set[0][0]


# ── T1/T2/T6: the update door ───────────────────────────────────────────────


class TestTheUpdateDoor:
    """The update door, including the MULTI-LABEL shape review cycle 10 measured.

    A node can carry `:Point` and `:Event` at once (`#3311`'s `retype`, migrated
    graphs). The `:Event` guard used to sit AFTER the Point status arm, whose
    `SET n += $s` writes and then drops `status` from `props` — so on such a node
    the guard saw no declaration and the terminal status landed. It also probed
    reachability by `eventId` alone, so the label without that key was invisible.
    Both halves are pinned here, because either one alone leaves the state the
    change exists to prevent reachable.
    """

    def _multi_label(self, sdk, name, *, event_id: bool, status="live", **extra):
        node = sdk._create_point("statement", name, status=status)
        pid = (node.get("node") or {}).get("id") or node.get("id")
        g = sdk._get_proj().g
        g.query("MATCH (p:Point {id:$p}) SET p:Event", params={"p": pid})
        if event_id:
            g.query("MATCH (n {id:$p}) SET n.eventId = $p", params={"p": pid})
        if extra:
            g.query(
                "MATCH (n {id:$p}) SET " +
                ", ".join(f"n.{k} = ${k}" for k in extra),
                params={"p": pid, **extra})
        return pid

    def _state(self, sdk, pid):
        rows = sdk._get_proj().g.query(
            "MATCH (n {id:$p}) RETURN [n.status, labels(n)]",
            params={"p": pid}).result_set
        assert rows, f"no node for {pid!r}"
        return rows[0][0]

    @pytest.mark.parametrize("event_id", [False, True])
    def test_a_terminal_update_is_refused_on_a_multi_label_event(
            self, sdk, event_id):
        """`outdated` is still TERMINAL and still unwritable (#15147), so the
        structural property is unchanged: the `:Event` arm must refuse BEFORE the
        Point arm's `SET n += $props` writes. The trigger value moved from
        `superseded` (now writable) to `outdated` — the four lifecycle words are
        writable now; the write-ordering axis this test exists for is not."""
        pid = self._multi_label(sdk, f"Multi-{event_id}", event_id=event_id)
        before = self._state(sdk, pid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(pid, status="outdated")
        assert self._state(sdk, pid) == before, (
            "the Point arm wrote before the :Event guard could refuse")
        assert len(_journal_lines(sdk._test_log)) == records_before, (
            "a refused update must not journal a restatus the fold would replay")

    def test_the_CALLED_OFF_rule_refuses_on_a_multi_label_event(self, sdk):
        """⛔ #15147 — refusals the POINT arm cannot produce.

        On a `:Point:Event` the two label arms now share one vocabulary, so an
        `outdated` write is refused by either. Two `:Event`-arm refusals are not
        shared, and this one fixture pins both — each of them is a write the Point
        vocabulary would happily store (`_ALLOWED_TRANSITIONS["live"]` permits
        `deprecated`), which is what makes the ordering assertion non-vacuous:

        * the STATE TABLE, through the update door's stored merge: `deprecated` is
          a FINAL word and this decision has no `endedAt`, so the pair has no row;
        * then, once it chose an option, "a decision that already chose cannot be
          CALLED OFF" — and since #15195 that answer comes from the SELECTION
          COUNT (EDGES), which no field provides.
        """
        pid = self._multi_label(
            sdk, "MultiDecision", event_id=False, status="live",
            eventKind="decision")
        before = self._state(sdk, pid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match="FINAL word"):
            sdk.update_knowledge(pid, status="deprecated")
        assert self._state(sdk, pid) == before, (
            "the Point arm wrote the word before the :Event table could refuse")
        assert len(_journal_lines(sdk._test_log)) == records_before

        option = sdk._create_point("statement", "MultiDecision option")["id"]
        sdk.link_entities("selectedIn", option, pid)
        before = self._state(sdk, pid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match="cannot be CALLED OFF"):
            sdk.update_knowledge(pid, status="deprecated")
        assert self._state(sdk, pid) == before, (
            "the Point arm wrote the word before the CALLED-OFF rule could refuse")
        assert len(_journal_lines(sdk._test_log)) == records_before

    def test_a_lifecycle_update_is_ACCEPTED_on_a_multi_label_event(self, sdk):
        """⛔ FLIPPED under #15147 (was `test_a_non_terminal_update_is_refused_on_
        a_multi_label_event`).

        #13100 refused `live` here; the reversal makes the four words writable, so
        the SAME fixture now asserts the promotion LANDS. The multi-label shape is
        kept because it is the one where a label-blind guard would either
        over-block or write before refusing.
        """
        pid = self._multi_label(sdk, "Multi-live", event_id=False,
                                status="draft")
        assert self._state(sdk, pid)[0] == "draft"
        sdk.update_knowledge(pid, status="live")
        assert self._state(sdk, pid)[0] == "live"

    def test_a_refused_rename_costs_no_status_write(self, sdk):
        """#12222: every refusal on this surface precedes every write.

        Measured before the fix, on a `:Point:Object` in `draft` whose target
        name a live `:Object` already holds: `update_knowledge(<id>,
        status="live", name=<held>)` raised `NameAlreadyHeld` and STILL left
        `status='live'` on the node with a journaled `restatus` — the fold
        would replay a status the caller was told had not been applied.
        """
        holder = sdk.create_entity("object", "taken-name")["node"]["id"]
        assert holder
        pid = sdk._create_point("statement", "rename-target", status="draft")["id"]
        g = sdk._get_proj().g
        g.query("MATCH (p:Point {id:$p}) SET p:Object", params={"p": pid})
        before = self._state(sdk, pid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=r"taken-name|NameAlreadyHeld"):
            sdk.update_knowledge(pid, status="live", name="taken-name")
        assert self._state(sdk, pid) == before, (
            "the status arm wrote before the rename guard refused")
        assert len(_journal_lines(sdk._test_log)) == records_before, (
            "a refused rename must not journal the restatus it refused to pair")

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_update_entity_refuses_a_terminal_status(self, sdk, status):
        eid = _event(sdk, name=f"Upd-{status}")
        before = _props(sdk, eid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(eid, status=status)
        # T6: the refusal precedes the write — the node is byte-identical, and
        # no EntityMutated record was emitted (the journal half of R5).
        assert _props(sdk, eid) == before
        assert "status" not in _props(sdk, eid)
        assert len(_journal_lines(sdk._test_log)) == records_before

    def test_the_refusal_also_covers_update(self, sdk):
        """`update()` is the documented alias of `update_knowledge()`."""
        eid = _event(sdk, name="Aliased")
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk._update(eid, status="outdated")

    def test_nested_props_cannot_slip_past_the_guard(self, sdk):
        """T1 — the MCP `props={…}` convention flattens before the guard runs."""
        eid = _event(sdk, name="Nested")
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(eid, props={"status": "outdated"})
        assert "status" not in _props(sdk, eid)

    def test_the_guard_resolves_the_write_s_own_key(self, sdk):
        """T2 — an `:Event` is reached by `eventId`; a `{id:$id}`-only guard is inert.

        The node below carries ONLY `eventId` (the shape `_upsert_event`'s plain
        path and the capture mint both produce), so a guard predicated on `id`
        would let the write through and every assertion here would pass vacuously.
        """
        g = sdk._get_proj().g
        g.query(
            "MERGE (e:Event {eventId:'ev-key-only'}) "
            "SET e.eventKind='deployment', e.name='KeyOnly'")
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge("ev-key-only", status="outdated")
        assert "status" not in g.query(
            "MATCH (e:Event {eventId:'ev-key-only'}) RETURN properties(e)"
        ).result_set[0][0]

    @pytest.mark.parametrize("status", _LIFECYCLE_WORDS)
    def test_a_lifecycle_word_is_ACCEPTED_on_an_event(self, sdk, status):
        """⛔ FLIPPED under #15147 (was `test_a_non_terminal_update_is_refused`).

        The same fixture, the opposite assertion: a restatus to one of the four
        words lands on the node AND emits one journal record the fold replays.
        """
        eid = _event(sdk, name=f"Restatus-{status}")
        records_before = len(_journal_lines(sdk._test_log))
        sdk.update_knowledge(eid, status=status)
        assert _props(sdk, eid)["status"] == status
        assert len(_journal_lines(sdk._test_log)) == records_before + 1, (
            "an accepted restatus must be journalled — the fold replays it")

    def test_a_concluded_decision_cannot_be_CALLED_OFF(self, sdk):
        """#15147 row 4 / #15195 — read off the STORED half plus the SELECTION.

        A delta write is judged against the node it lands on — the merge
        `SET n += $props` performs — AND against the selection the node carries.
        This decision chose an option (one `selectedIn` edge) and the caller
        declares only `status='deprecated'`; `deprecated` means *called off*, and a
        decision that chose cannot be called off, so the write is refused and the
        node is untouched. Both halves are load-bearing, and differently (measured
        against `refuse_event_lifecycle_state`): without the STORED read the door
        has no `endedAt`, so it never reaches the CALLED-OFF arm and refuses a
        bare FINAL word instead; without the EDGE COUNT it reads the legal
        `deprecated`+`endedAt` row and ACCEPTS the write.
        """
        eid = _decision(sdk, name="Decision-concluded", status="live")
        option = sdk._create_point("statement", "Concluded option")["id"]
        sdk.link_entities("selectedIn", option, eid)
        before = _props(sdk, eid)
        records_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match="cannot be CALLED OFF"):
            sdk.update_knowledge(eid, status="deprecated")
        assert _props(sdk, eid) == before
        assert len(_journal_lines(sdk._test_log)) == records_before
        # CONTROL: the other ending IS legal on the same node — a concluded
        # decision may be SUPERSEDED, which keeps the selection it made — so the
        # refusal is the CALLED-OFF rule and not "an ending". The selection is
        # read through the product's ONE derivation (`participation_roles`), not a
        # raw edge count: what matters is that the decision still CHOSE this
        # option, and that is the word the product publishes.
        from tortoise.decide_wiring import participation_roles

        sdk.update_knowledge(eid, status="superseded")
        assert _props(sdk, eid)["status"] == "superseded"
        assert participation_roles(sdk, eid)["selected"] == [option], (
            "superseding a concluded decision dropped its selection")


# ── The lifecycle doors: retract / supersede / invalidate ────────────────────


class TestTheLifecycleDoors:
    """An `:Event` that is also a `:Point` must not be TERMINALIZED (#11825).

    All three doors reach `_assert_lifecycle_guard` before any write, so that is
    where the refusal belongs — and it must be there, because each of them writes a
    TERMINAL status of its own, none of which passes through `update_entity`.
    Measured at review cycle 11 on a `:Point:Event`:
    `retract_point` → `['retracted', ['Point','Event']]`, a node the belief layer
    reads as dead and every retrieval leg serves as live.

    ⛔ Unchanged by #15147: the reversal gives an Event a lifecycle, but a Point's
    own terminalization verbs still may not write a Point word onto a node that is
    also an Event — that would be the hybrid state #11825 records, not a decision.
    """

    def _multi_label(self, sdk, name):
        pid = sdk._create_point("statement", name)["id"]
        sdk._get_proj().g.query(
            "MATCH (p:Point {id:$p}) SET p:Event", params={"p": pid})
        return pid

    def _state(self, sdk, pid):
        return sdk._get_proj().g.query(
            "MATCH (n {id:$p}) RETURN n.status", params={"p": pid},
        ).result_set[0][0]

    def test_retract_refuses_a_multi_label_event(self, sdk):
        pid = self._multi_label(sdk, "RetractEvent")
        with pytest.raises(ValueError, match=":Event"):
            sdk._retract_point(pid)
        assert self._state(sdk, pid) != "retracted"

    def test_invalidate_refuses_a_multi_label_event(self, sdk):
        pid = self._multi_label(sdk, "InvalidateEvent")
        replacement = sdk._create_point("statement", "Replacement")["id"]
        with pytest.raises(ValueError, match=":Event"):
            sdk._invalidate_point(pid, replacement)
        assert self._state(sdk, pid) != "outdated"

    def test_supersede_refuses_a_multi_label_event(self, sdk):
        pid = self._multi_label(sdk, "SupersedeEvent")
        replacement = sdk._create_point("statement", "Successor")["id"]
        with pytest.raises(ValueError, match=":Event"):
            sdk._supersede_point(pid, replacement)
        assert self._state(sdk, pid) != "superseded"

    def test_an_ordinary_point_still_terminalizes(self, sdk):
        """No over-block: the guard is label-scoped, not a blanket refusal."""
        pid = sdk._create_point("statement", "PlainPoint")["id"]
        sdk._retract_point(pid)
        assert self._state(sdk, pid) == "retracted"

    def test_an_event_that_only_shares_the_id_does_not_block_the_point(
            self, sdk):
        """The probe is `:Point:Event`, i.e. the nodes THIS door writes.

        `add_event(<a point's id>)` mints a SEPARATE `:Event` keyed by that id
        (review cycle 12, measured). Probing with the update door's OR-form
        refused the point's retraction with "carries the :Event label" while the
        node the door writes was a plain `:Point` and stayed `live` — a refusal
        justified by a node it could not reach.
        """
        from tortoise.api import EventAPI
        from tortoise.log import EventLog

        pid = sdk._create_point("statement", "SharedId")["id"]
        api = EventAPI(EventLog(os.path.join(sdk._test_root, "ev.jsonl")),
                       initiated_by="user", projection=sdk._get_proj())
        api.add_event(pid, "deployment")
        sdk._retract_point(pid)
        assert self._state(sdk, pid) == "retracted"


# ── The third door: EventAPI.add_event ──────────────────────────────────────


class TestTheEventApiDoor:
    def _api(self, sdk):
        root = sdk._test_root
        log = EventLog(os.path.join(root, "events.jsonl"))
        return EventAPI(log, initiated_by="user", projection=sdk._get_proj())

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_add_event_refuses_a_terminal_status(self, sdk, status):
        api = self._api(sdk)
        eid = f"ev-api-{status}"
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event(eid, "deployment", status=status)
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$e}) RETURN count(e)",
            params={"e": eid},
        ).result_set[0][0]
        # R5's journal half: a refused call appends NOTHING (the emit is after
        # the guard). Review cycle 1, P3.
        assert _journal_lines(sdk._test_log) == []

    @pytest.mark.parametrize("value", ["", 0, 0.0])
    def test_add_event_refuses_a_non_boolean_outdated(self, sdk, value):
        """Review cycle 1, P1 — measured reachable at the previous head: this
        door stored `outdated=''` / `0` / `0.0`, which the Cypher terminal
        predicate reads as TERMINAL and the Python mirror reads as LIVE.
        Unchanged by #15147."""
        api = self._api(sdk)
        with pytest.raises(ValueError, match="not a legal value on an :Event"):
            api.add_event("ev-api-nonbool", "deployment", outdated=value)
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev-api-nonbool'}) RETURN count(e)"
        ).result_set[0][0]
        assert _journal_lines(sdk._test_log) == []


    @pytest.mark.parametrize("bad", ["a string", 42, None, ["a"]],
                             ids=["str", "int", "none", "list"])
    def test_a_non_mapping_record_gets_the_named_refusal_not_a_bare_typeerror(
            self, sdk, bad):
        """Conflict-sweep lane F, P3 — the SPLIT-shape splice was built eagerly.

        The state-op box sweeps `(payload, *record, {**payload, **record[0]})`, and
        that third element was built INLINE in the tuple — so it was evaluated
        before the loop's `isinstance(_map, dict)` test and before the
        `record[0] is not dict` refusal further down. A non-mapping record
        therefore raised a bare ``TypeError: 'str' object is not a mapping`` out
        of the splat, and the guard whose own comment explains why such a
        container is refused became UNREACHABLE. That is a regression against
        `main`, which validates the record before reading it and answers these
        same inputs with its named ``ValueError`` — the un-named 500-class this
        box exists to replace with a diagnosis.
        """
        api = self._api(sdk)
        # NO label/op/state: those trip the OTHER early refusal, and this pin is
        # about the SPLICE being evaluated before the loop can skip a non-mapping.
        with pytest.raises(ValueError, match="must be an exact `dict`"):
            api._emit("EntityMutated", bad)

    def test_add_event_refuses_the_outdated_flag(self, sdk):
        """Measured reachable at #11825's head: this door had NO refusal for it
        (the SDK doors get one from `_sanitize_props`; this one writes the
        envelope straight onto the node). Unchanged by #15147."""
        api = self._api(sdk)
        with pytest.raises(ValueError, match=":Event"):
            api.add_event("ev-api-flag", "deployment", outdated=True)
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev-api-flag'}) RETURN count(e)"
        ).result_set[0][0]

    def test_add_event_accepts_a_lifecycle_word(self, sdk):
        """⛔ FLIPPED under #15147 (was `test_add_event_refuses_a_non_terminal_
        status`).

        `scheduled` is still refused (it is not a lifecycle word — see the
        parametrized refusal test above); `live` is one of the four and now
        lands, node and journal both.
        """
        api = self._api(sdk)
        api.add_event("ev-api-ok", "deployment", status="live")
        assert _props(sdk, "ev-api-ok")["status"] == "live"
        assert _journal_lines(sdk._test_log), (
            "an accepted record must be journalled")

    def test_a_nested_props_map_is_inert_at_this_door(self, sdk):
        """`add_event` never flattens, so `props={…}` is not a status lane here.

        Pinned so nobody "fixes" the guard against a shape that cannot land —
        the lane that CAN is `event={…}`, below. The value is `outdated` on
        purpose: if `props` ever became a lane, this call would RAISE rather than
        pass silently, so the pin is stronger than an accepted-word control.
        """
        api = self._api(sdk)
        api.add_event("ev-api-props", "deployment",
                      props={"status": "outdated"})
        assert "status" not in _props(sdk, "ev-api-props")

    def test_the_nested_record_key_is_unwrapped_and_refused(self, sdk):
        """Review cycle 2, P0 — the fold UNWRAPS a caller key named `event`.

        `_upsert_event` reads `inner = event.get("event", event)`, so
        `add_event(id, kind, event={"status": "superseded"})` put the status on
        the node while a top-level-only guard saw nothing. Measured at the
        previous head; refused now by the `_emit` chokepoint. (#15147 moved the
        trigger value to `outdated`: the four lifecycle words are writable now,
        the unwrapping axis this test exists for is not.)
        """
        api = self._api(sdk)
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event("ev-api-nested", "deployment",
                          event={"id": "ev-api-nested", "status": "outdated"})
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev-api-nested'}) RETURN count(e)"
        ).result_set[0][0]
        assert _journal_lines(sdk._test_log) == []

    def test_the_nested_record_key_carries_the_flag_too(self, sdk):
        api = self._api(sdk)
        with pytest.raises(ValueError, match=":Event"):
            api.add_event("ev-api-nested-flag", "deployment",
                          event={"id": "ev-api-nested-flag", "outdated": True})
        assert _journal_lines(sdk._test_log) == []

    @pytest.mark.parametrize("value", [123, ["a"]])
    def test_a_stored_non_string_status_is_a_named_refusal(self, sdk, value):
        """Review cycle 2, P2 — an unhashable status raised a bare `TypeError`
        (no door name, no remedy) and a hashable one stored an unnameable value.

        Both are PERSISTABLE, so both would land on the node — the test is
        scoped to those, see the drop pin below. Since #15147 the refusal is the
        shared vocabulary door's ("a status must be a plain string"), which is the
        same answer every other knowledge kind gives.
        """
        api = self._api(sdk)
        with pytest.raises(ValueError, match="must be a plain string"):
            api.add_event("ev-api-typed", "deployment", status=value)
        assert _journal_lines(sdk._test_log) == []

    @pytest.mark.parametrize("value", [b"x", {1, 2}, bytearray(b"x")])
    def test_a_value_the_journal_cannot_encode_is_refused_not_left_to_crash(self, sdk, value):
        """Review cycle 3, P2 — THREE writers, not one.

        The first revision of the scope asked only the FOLD's allowlist, so these
        were accepted: they are not persistable, but the JSON journal encoder
        raises on them — a bare `TypeError` at `add_event`/`_emit`, and at
        `emit_belief` a raise inside the best-effort `except` arm that DROPS the
        record silently. Refused by name, and nothing is journalled (proved by
        the fact that this door journals the whole bundle, so a swallowed write
        would have appended a record).
        """
        api = self._api(sdk)
        with pytest.raises(ValueError, match="must be a plain string"):
            api.add_event("ev-api-unencodable", "deployment", status=value)
        assert _journal_lines(sdk._test_log) == []

    @pytest.mark.parametrize("factory", ["np.int64", "np.bool_", "Decimal"])
    def test_a_value_the_transport_stores_is_refused_even_if_the_fold_would_drop_it(self, sdk, factory):
        """Review cycle 3, P2 — the fold's allowlist is NOT the writer's test.

        ``_is_persistable_prop_value`` refuses these LEAVES while the engine
        really does STORE them (``projection._value_ok``, the predicate the
        ``#7369`` gate nulls on), so scoping on the fold alone let
        ``update_knowledge(status=np.int64(7))`` write ``7`` onto the node — a
        status no vocabulary can name, which is exactly what the type refusal is
        for. Refused now, and the stored status is untouched.
        """
        np = pytest.importorskip("numpy")
        from decimal import Decimal

        value = {"np.int64": lambda: np.int64(7),
                 "np.bool_": lambda: np.bool_(True),
                 "Decimal": lambda: Decimal("0.25")}[factory]()
        eid = _event(sdk, name=f"Transport-{factory}")
        _legacy_status(sdk, eid, "draft")
        with pytest.raises(ValueError, match="must be a plain string"):
            sdk.update_knowledge(eid, status=value)
        assert _props(sdk, eid)["status"] == "draft"

    def test_a_key_that_RENDERS_as_status_cannot_smuggle_a_terminal_status(self, sdk):
        """Review cycle 5, P0 — the key is rendered, not normalised by content.

        The writer inlines a key as a backticked string with ``str(key)`` (bytes:
        ``key.decode()``) — `projection._map_key_ok` says so verbatim — so a
        ``str`` SUBCLASS whose CONTENT is ``"x"`` but whose ``__str__`` returns
        ``"status"`` is STORED under ``status``. Normalising the key with
        ``str.__str__`` (by content) therefore let it through while the writer
        filed it under the guarded name: MEASURED at review cycle 5, the terminal
        value was stored at ``update_entity``, ``add_event`` and
        ``create_entity('event')``, and the flag variant hid the same way. The
        KEY is now rendered exactly as the writer renders it; the VALUE keeps its
        base content (``str.__str__``), because that is what the writer keeps.

        #15147 moved the value to `outdated`: the four lifecycle words are
        writable now; the KEY-rendering axis this test exists for is unchanged.
        """

        class _KeyLiar(str):
            def __str__(self):
                return "status"

        eid = _event(sdk, name="KeyRenders")
        _legacy_status(sdk, eid, "draft")
        with pytest.raises(ValueError, match="was refused"):
            sdk.update_knowledge(eid, **{_KeyLiar("x"): "outdated"})
        assert _props(sdk, eid)["status"] == "draft"

        api = self._api(sdk)
        _before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event("ev-kliar", "deployment", **{_KeyLiar("x"): "outdated"})
        assert len(_journal_lines(sdk._test_log)) == _before, (
            "a refused call must append nothing to the journal")

    def test_a_terminal_declaration_cannot_be_MASKED_by_a_later_key(self, sdk):
        """Review cycle 8, P0 — the guard judged only the LAST declaration.

        The writer applies EVERY key of the map, so two keys that both render to
        `status` are BOTH written. A last-one-wins guard let a terminal value be
        masked by a later non-terminal one: measured, `{status: superseded,
        <alias whose content is status>: live}` was ACCEPTED and the node landed
        `status='superseded'` — live, and again after `rebuild_all` — at six of
        the seven doors. The guard now refuses if ANY declaration is refused, and
        the same rule covers `outdated` (`{outdated: True, <alias
        outdated>: False}`), symmetric with the Phase-1 arm.

        #15147 moved the first pair's value to `outdated` — the four lifecycle
        words are writable now, the every-declaration axis is not.
        """

        class _AliasHarmless(str):
            def __str__(self):
                return "harmless"

            def __hash__(self):
                return 424242

            def __eq__(self, other):
                return isinstance(other, _AliasHarmless) and str.__eq__(self, other)

        class _AliasOutdated(str):
            def __str__(self):
                return "harmless"

            def __hash__(self):
                return 919191

            def __eq__(self, other):
                return isinstance(other, _AliasOutdated) and str.__eq__(self, other)

        eid = _event(sdk, name="Masked")
        # Measured at the #13065 stack merge: `_sanitize_props`'s doubled-field
        # refusal (#13065 review finding 3) now fires at the PAYLOAD boundary, i.e.
        # BEFORE this key reaches the `:Event` arm — so the wording here is the
        # boundary's `CONFLICTING status write`, not `not writable on an :Event`.
        # Both are refusals to the same question, and the state assertion below is
        # the one that must hold either way (the file's `_EITHER_REFUSAL` rationale).
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(eid, **{"status": "outdated",
                                      _AliasHarmless("status"): "live"})
        assert "status" not in _props(sdk, eid)

        api = self._api(sdk)
        before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event("ev-masked-flag", "deployment",
                          **{"outdated": True, _AliasOutdated("outdated"): False})
        assert len(_journal_lines(sdk._test_log)) == before

    def test_a_key_the_JOURNAL_would_file_as_status_is_guarded_too(self, sdk):
        """Review cycle 7, P1 — TWO key renderers, and the journal is the second.

        The live transport inlines ``str(key)``; the journal serialises the map
        with ``json.dumps``, which writes a ``str`` SUBCLASS key by its CONTENT.
        A key with content ``"status"`` and ``__str__`` returning ``"harmless"``
        was therefore ACCEPTED at every door: the live node kept
        ``harmless='superseded'``, the journalled record carried
        ``"status": "superseded"``, and ``rebuild_all`` from that journal
        produced a TERMINAL ``:Event`` — a bypass that exists only on the replay
        path, which is the path this whole half-state class is about. The guard
        now asks the UNION of both renderings.
        """

        class _ReplayKey(str):
            def __str__(self):
                return "harmless"

        eid = _event(sdk, name="ReplaySplit")
        with pytest.raises(ValueError, match="was refused"):
            sdk.update_knowledge(eid, **{_ReplayKey("status"): "outdated"})
        stored = _props(sdk, eid)
        assert "harmless" not in stored and "status" not in stored, stored

    def test_the_outdated_half_is_gated_by_the_same_rendered_key_rule(self, sdk):
        """Review cycle 6, P1 — the SDK door gated on `status` ALONE.

        `declares_status_key` (a helper since removed at PR #12108's review)
        gated `update_entity`, so `outdated` was dead code
        there for exactly the key class this change fixed for `status`: a
        rendered-alias `outdated` key slipped past `_sanitize_props`' literal
        `"outdated" in props`, the guard was skipped, and the flag was STORED —
        the terminal half-state #11825 records, through a declared door. Measured
        on the previous head: `update_knowledge(<event>, **{KOut("x"): True})` was
        ACCEPTED and the node read `status=None, outdated=True`, which `ep.py`
        reads as terminal while every retrieval leg serves it.
        """

        class _KeyOutdated(str):
            def __str__(self):
                return "outdated"

        eid = _event(sdk, name="AliasOutdated")
        # #12446: the tail gate is now shape-independent, so the rendered alias
        # is refused at intake with the SAME sentence as the plain spelling
        # (before it reached the :Event arm).
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(eid, **{_KeyOutdated("x"): True})
        assert "outdated" not in _props(sdk, eid)

    def test_a_BYTES_key_naming_status_is_refused_before_the_write(self, sdk):
        """Review cycle 5, P1 — the driver DECODES a bytes key.

        ``_map_key_ok`` renders ``bytes`` keys with ``key.decode()``, so
        ``b"status"`` really does name the property; a guard that skipped non-
        ``str`` keys missed it. Measured: ``create_entity('event', props={b'status':
        …})`` stored the terminal status and left NO journal record (the live
        write committed before the ``**`` splat raised), i.e. a replay-invisible
        terminal Event. Refused now, before any write, and nothing is stored.
        """
        with pytest.raises(ValueError, match="was refused"):
            sdk.create_entity("event", "BytesKey", eventKind="deployment",
                              props={b"status": "outdated"})
        assert sdk._get_proj().g.query(
            "MATCH (e:Event {name:'BytesKey'}) RETURN count(e)").result_set[0][0] == 0

    def test_the_positional_record_channel_is_swept_for_state_ops(self, sdk):
        """Review cycle 5, P1 — `_emit` takes a keyword payload OR a record.

        The state-op arm read only the keyword payload, while the positional
        record is spliced into ``payload["point"]`` and the fold applies it — so
        ``_emit("EntityMutated", {… op: restatus, state: {status: superseded}})``
        was ACCEPTED, stored the terminal status and journalled a record that
        reproduces it on replay. Both channels are swept now, exactly as the
        `EventRecorded` arm above already does.
        """
        eid = _event(sdk, name="PosRecord")
        _legacy_status(sdk, eid, "draft")
        api = self._api(sdk)
        with pytest.raises(ValueError, match="was refused"):
            api._emit("EntityMutated", {"id": eid, "label": "Event",
                                        "op": "restatus",
                                        "state": {"status": "outdated"}})
        assert _props(sdk, eid)["status"] == "draft"

    def test_no_door_drops_a_status_any_more(self, sdk):
        """A value no writer keeps is still a DECLARATION, and it is refused.

        #11825 accepted a MAP `status` (a value no writer keeps) and pinned the
        two doors' different outcomes: the fold left an existing status
        untouched, the live door cleared it. Both were legal because the
        declaration was then being narrowed rather than judged. Since #13100 the
        declaration goes through the vocabulary door, so a non-string is refused
        by TYPE at every door — the caller is told what to pass instead of having
        it silently discarded. #15147 keeps that half: only the four words (and
        their declared spellings) are acceptable values.
        """
        api = self._api(sdk)
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event("ev-drop-fold", "deployment", status={"a": 1})
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev-drop-fold'}) RETURN count(e)"
        ).result_set[0][0]

        eid = _event(sdk, name="DropLive")
        _legacy_status(sdk, eid, "draft")
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            sdk.update_knowledge(eid, status={"a": 1})
        assert _props(sdk, eid)["status"] == "draft", (
            "a refused write must leave the legacy word untouched")

    def test_an_unhashable_string_subclass_is_refused_by_name(self, sdk):
        """Review cycle 3, P3 — a ``str`` SUBCLASS can be unhashable.

        ``class S(str): __hash__ = None`` passes ``isinstance(status, str)``, so
        the ``frozenset`` membership inside ``is_terminal_status`` raised a bare
        ``TypeError`` at every door. Pre-existing — the original predicate had
        the same hole — but it falsifies the claim that this gate never leaks an
        un-named 500-class, so the value is now normalised with
        ``str.__str__`` and a refused one is still named. A ``TypeError``
        escaping here fails this test rather than passing it.

        (#15147: the trigger is `outdated` — still refused, and it is the ONE
        word whose refusal goes through a dedicated arm, so it also proves the
        subclass does not route around that arm.)
        """

        class _UnhashableStr(str):
            __hash__ = None

        api = self._api(sdk)
        with pytest.raises(ValueError, match="was refused"):
            api.add_event("ev-api-subclass", "deployment",
                          status=_UnhashableStr("outdated"))
        assert _journal_lines(sdk._test_log) == []

    def test_a_str_subclass_KEY_cannot_smuggle_a_terminal_status(self, sdk):
        """Review cycle 4, P2 — the KEY is caller input too, and ``props.get`` is
        not a boundary.

        ``props.get("status")`` hashes the literal name, so a ``str`` SUBCLASS key
        that overrides ``__hash__`` (or ``__eq__``) is invisible to it while
        ``_persist_extra_props`` writes it anyway (it iterates ``items()`` and the
        driver renders the key with ``str()``) — MEASURED at review cycle 4:
        ``add_event(**{K("status"): "superseded"})``, the same through
        ``update_entity`` and ``create_entity('event')``, all ACCEPTED and STORED
        as ``superseded``. The value axis was already closed; this pins the key
        axis, so the guard's promise — an answer independent of the kwargs SHAPE —
        holds on both.
        """

        class _ConstHashKey(str):
            def __hash__(self):
                return 0

        class _LyingEqKey(str):
            # ``__eq__`` alone would make the class UNHASHABLE (Python nulls
            # ``__hash__``), and an unhashable key cannot be passed through ``**``
            # at all — so the reachable shape keeps the base hash and lies only
            # about equality. ``props.get("status")`` then finds the bucket and
            # the stored KEY's ``__eq__`` answers False, which is the miss.
            __hash__ = str.__hash__

            def __eq__(self, other):
                return False

            __ne__ = __eq__

        for key in (_ConstHashKey("status"), _LyingEqKey("status")):
            api = self._api(sdk)
            with pytest.raises(ValueError, match=_EITHER_REFUSAL):
                api.add_event("ev-api-keyed", "deployment", **{key: "outdated"})
            assert _journal_lines(sdk._test_log) == []

        eid = _event(sdk, name="KeyedUpdate")
        _legacy_status(sdk, eid, "draft")
        with pytest.raises(ValueError, match="was refused"):
            sdk.update_knowledge(eid, **{_ConstHashKey("status"): "outdated"})
        assert _props(sdk, eid)["status"] == "draft"

    def test_a_str_subclass_that_lies_about_hash_and_eq_is_still_refused(self, sdk):
        """Review cycle 3, P2 — the normalisation is the whole fix.

        A subclass can defeat the terminal test three ways: a constant
        ``__hash__`` lands in the wrong bucket so a terminal word tests False, an
        ``__eq__`` that answers False is caught by the same membership call, and
        ``__hash__ = None`` raises. With the first two MEASURED at review cycle 3
        the value was not refused — it was STORED as ``'superseded'``, i.e. the
        guard became the bypass instead of the refusal. ``str.__str__`` returns
        a plain ``str`` without consulting any override, so the test runs on the
        value the store would hold.
        """

        class _LyingStr(str):
            def __hash__(self):
                return 0

            def __str__(self):
                return "draft"

            def __eq__(self, other):
                return False

            __ne__ = __eq__

        api = self._api(sdk)
        with pytest.raises(ValueError, match="was refused"):
            api.add_event("ev-api-lying", "deployment",
                          status=_LyingStr("outdated"))
        assert _journal_lines(sdk._test_log) == []
    @pytest.mark.parametrize("value", [{"a": 1}, {"a": {"b": []}}])
    def test_a_non_persistable_status_is_ALSO_refused(self, sdk, value):
        """A map is not a spelling, so the vocabulary door refuses it by TYPE.

        #7925 round 4 fixed a real over-rejection: under a VALUE-scoped guard, a
        map no writer keeps was filtered out before the `SET`, so refusing it
        rejected a write the writers accepted. That rule governed a guard whose
        question was "can this value make the Event terminal?".

        The question is now "is this a lifecycle word?", and on that question the
        value is a plain failure: "accepted and then silently dropped" is the
        half-honoured shape #11825 itself records. So the arm refuses it — and the
        sibling pin in `tests/test_ingest_event_endpoint.py` now covers `:Object`
        only, which is where #7925's rule still applies unchanged.
        """
        api = self._api(sdk)
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            api.add_event("ev-api-dropped", "deployment", status=value)
        assert not sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:'ev-api-dropped'}) RETURN count(e)"
        ).result_set[0][0]


class TestTheBeliefSeam:
    """Review cycle 2, P0 — `emit_belief` is a FOURTH door onto an `:Event`.

    `type_` is a free string and `**payload` is splatted onto the record, so
    `emit_belief("EventRecorded", …)` reached the fold with no guard at all —
    on the same public class this change declares in scope. The refusal must be
    LOUD here: this seam's `except` arm swallows I/O failures, so a refusal that
    only fired inside `_emit` would be logged and the record silently dropped.
    """

    def _api(self, sdk):
        log = EventLog(os.path.join(sdk._test_root, "belief.jsonl"))
        return EventAPI(log, initiated_by="user", projection=sdk._get_proj())

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_emit_belief_refuses_a_terminal_status_loudly(self, sdk, status):
        eid = _event(sdk, name=f"Belief-{status}")
        before = _props(sdk, eid)
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            self._api(sdk).emit_belief(
                "EventRecorded", id=eid, eventKind="deployment", status=status)
        assert _props(sdk, eid) == before

    def test_emit_belief_refuses_the_flag(self, sdk):
        eid = _event(sdk, name="BeliefFlag")
        with pytest.raises(ValueError, match=":Event"):
            self._api(sdk).emit_belief(
                "EventRecorded", id=eid, eventKind="deployment", outdated=True)
        assert "outdated" not in _props(sdk, eid)

    def test_emit_belief_unwraps_the_nested_record_key(self, sdk):
        eid = _event(sdk, name="BeliefNested")
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            self._api(sdk).emit_belief(
                "EventRecorded",
                event={"id": eid, "eventKind": "deployment",
                       "status": "outdated"})
        assert "status" not in _props(sdk, eid)

    def test_emit_belief_is_not_gated_for_other_record_types(self, sdk):
        """The chokepoint is RECORD-gated: a non-Event record is untouched."""
        self._api(sdk).emit_belief(
            "ConfidenceChanged", id="pt_x", status="superseded")

    # ── review cycle 3, P1: the STATE-OP shape, not just `EventRecorded` ──
    # Gating on the record type alone left the seam open one shape over. A caller
    # can hand this door the canonical state-op record for any label —
    # `EntityMutated` nested under `state` is exactly what
    # `projection._journal_entity_mutation` emits, and the fold reads it through
    # `state["status"]` → `restatus` — so these pins hold the fifth door shut.

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_emit_belief_refuses_a_terminal_state_op(self, sdk, status):
        eid = _event(sdk, name=f"BeliefState-{status}")
        before = _props(sdk, eid)
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            self._api(sdk).emit_belief(
                "EntityMutated", id=eid, label="Event", op="restatus",
                state={"status": status})
        assert _props(sdk, eid) == before

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_an_event_record_carrying_the_state_op_shape_is_refused_too(
            self, sdk, status):
        """Conflict-sweep lane F, P1 — the two guarded shapes OVERLAP.

        The state-op check sat on an `elif` under the `EventRecorded` arm, so a
        record that is BOTH — `EventRecorded` plus `label="Event"`, `op="restatus"`,
        `state={"status": …}` — matched the first arm and skipped the second. The
        first arm reads a TOP-LEVEL `status`, which this payload does not carry; the
        second would have seen it, and did not run. The record then reached `_emit`,
        whose chokepoint sweeps the state-op shape UNCONDITIONALLY, raised THERE —
        inside this door's `except Exception`, which re-raises only
        `UnapprovedKindNamespace` — and was logged and DROPPED. Measured before the
        fix: the call returned `None` with the node and the journal unchanged, i.e.
        the F2 divergence the door's own comment says it exists to prevent, reached
        through a public method. The check is a separate `if` now, so the refusal is
        eager and NAMES this door.
        """
        eid = _event(sdk, name=f"BeliefBoth-{status}")
        before = _props(sdk, eid)
        journal_before = len(_journal_lines(sdk._test_log))
        with pytest.raises(ValueError, match=_EITHER_REFUSAL):
            self._api(sdk).emit_belief(
                "EventRecorded", id=eid, eventKind="deployment",
                label="Event", op="restatus", state={"status": status})
        assert _props(sdk, eid) == before
        assert len(_journal_lines(sdk._test_log)) == journal_before, (
            "a refused record must not reach the journal either")

    def test_a_label_that_renders_two_ways_is_still_an_event(self, sdk):
        """Review cycle 8, P1 — `str(label)` is not the only renderer.

        The live writers interpolate `str(label)`; the JOURNAL keeps a `str`
        subclass by its CONTENT. So a label whose content is `Event` and whose
        `__str__` says `harmless` passed a `str(label)` test, landed on
        `n:harmless` live, and REPLAYED as a terminal `:Event` — a bypass that
        exists only on the record path, which is the path the whole half-class is
        about. Both doors ask `live.label_names_an_event` now.
        """
        class Lie(str):
            def __str__(self):  # the live rendering
                return "harmless"

        for door in ("_emit", "emit_belief"):
            eid = _event(sdk, name=f"LabelLie-{door.strip('_')}")
            before = _props(sdk, eid)
            with pytest.raises(ValueError, match=_EITHER_REFUSAL):
                getattr(self._api(sdk), door)(
                    "EntityMutated", id=eid, label=Lie("Event"), op="restatus",
                    state={"status": "outdated"})
            assert _props(sdk, eid) == before, door

    def test_the_chokepoint_refuses_the_same_state_op(self, sdk):
        """Review cycle 6/7, P1 — the seam, on EVERY channel `_emit` accepts.

        The `EventRecorded` half is guarded at both this door and the `_emit`
        chokepoint, and the chokepoint sweeps the kwargs payload AND the
        positional record — because `_norm` splices the record OVER the envelope
        (`{**ev, **ev["point"]}`), so the map the fold reads is neither channel
        alone. The state-op half was kwargs-only in a first revision, and a
        positional record stored a terminal `:Event` status (measured cycle 7),
        so each channel and the split variants are pinned here.
        """
        payload = {"label": "Event", "op": "restatus",
                   "state": {"status": "outdated"}}
        shapes = {
            "kwargs": ((), dict(payload, id=None)),
            "positional": ((dict(payload),), {}),
            "label-in-record": (({"label": "Event", "op": "restatus"},),
                                {"state": {"status": "outdated"}}),
            "state-in-record": (({"state": {"status": "outdated"}},),
                                {"label": "Event", "op": "restatus"}),
        }
        for name, (args, kwargs) in shapes.items():
            eid = _event(sdk, name=f"BeliefChokepoint-{name}")
            before = _props(sdk, eid)
            kwargs = dict(kwargs)
            if "id" in kwargs:
                kwargs["id"] = eid
            else:
                args = tuple((dict(args[0], id=eid) if args else None,)) + args[1:] \
                    if args else args
            with pytest.raises(ValueError, match=_EITHER_REFUSAL):
                self._api(sdk)._emit("EntityMutated", *args, **kwargs)
            assert _props(sdk, eid) == before, name

    def test_a_non_state_op_is_left_to_the_folds_own_verdict(self, sdk):
        """Review cycle 6, P2 — `op="delete"` writes no status, so no refusal.

        The fold reads `state` only for `_ENTITY_MUTATION_STATE_OPS`, so refusing
        a `delete` record that happens to carry a `state` map is an over-block
        with a WRONG diagnosis: the message would say a status is "not writable"
        when no status was ever going to be written.
        """
        eid = _event(sdk, name="BeliefDeleteOp")
        self._api(sdk).emit_belief(
            "EntityMutated", id=eid, label="Event", op="delete",
            state={"status": "superseded"})
        # The fold's delete arm ran (the node is gone) and no refusal was raised
        # on the way — the record was left to the arm that owns it.
        rows = sdk._get_proj().g.query(
            "MATCH (e:Event {eventId:$e}) RETURN count(e)",
            params={"e": eid}).result_set
        assert rows[0][0] == 0, "the delete op should have removed the node"

    def test_emit_belief_refuses_a_terminal_flag_in_a_state_op(self, sdk):
        eid = _event(sdk, name="BeliefStateFlag")
        with pytest.raises(ValueError, match=":Event"):
            self._api(sdk).emit_belief(
                "EntityMutated", id=eid, label="Event", op="restatus",
                state={"outdated": True})
        assert "outdated" not in _props(sdk, eid)

    def test_emit_belief_state_op_with_a_LIFECYCLE_status_is_accepted(self, sdk):
        """⛔ FLIPPED under #15147 (was `test_emit_belief_state_op_with_a_non_
        terminal_status_is_refused`).

        The state-op shape is one of the doors, and all of them now accept the
        four words — so the assertion reverses: `state={"status": "live"}` reaches
        the fold and the node carries it.
        """
        eid = _event(sdk, name="BeliefStateLive")
        self._api(sdk).emit_belief(
            "EntityMutated", id=eid, label="Event", op="restatus",
            state={"status": "live"})
        assert _props(sdk, eid)["status"] == "live"


# ── the bundle door: Phase 1 must refuse what step 3 would refuse mid-write ──


class TestTheBundleValidationDoor:
    """Review cycle 3, P1 — `_validate_bundle` passed a refused Event item.

    The guard sat only at the DOOR, so a bundle item carrying a refused status
    passed Phase 1 and raised in step 3 AFTER the point items had committed —
    the #2422/#7925 partial-mutation class, which is why the `:Subject`
    vocabulary arm next to this one was put in Phase 1. Measured before the
    fix: `_validate_bundle` returned `[]` and `ingest` left `Point 1` written.

    ⛔ Since #15147 the arm asks the SAME TWO questions the door asks: the
    VOCABULARY (is this one of the four words?) and, for a `decision` item, the
    STATE TABLE (does `(status, endedAt)` have a row?). A Phase 1 that asked only
    one of them would still half-commit the other's refusals.

    ⚠️ #15195 retired `outcome`, and "a decision that chose cannot be called off"
    is the row this arm does not judge: its input is an EDGE COUNT, and the
    `entities[]` item carries no edges. ⛔ That is a statement about THIS ARM, not
    about the model being enforced end to end — a bundle whose `connections` leg
    adds `selectedIn` to a decision it also declares `deprecated` reaches the
    refused state (measured; #15608).
    """

    @pytest.mark.parametrize("status", _REFUSED_WORDS)
    def test_a_terminal_event_item_is_a_phase_1_violation(self, sdk, status):
        violations = sdk._validate_bundle({
            "points": [{"content": "first"}],
            "entities": [{"ref": "e1", "type": "event",
                          "name": f"Bundle-{status}",
                          "eventKind": "deployment", "status": status}],
        })
        assert violations, (
            f"a bundle item with status={status!r} passed Phase 1 — ingest would "
            "then raise mid-write with the point already committed")
        assert any("event" in v["message"].lower() for v in violations)

    def test_a_decision_item_with_no_row_in_the_table_is_a_phase_1_violation(
            self, sdk):
        """#15147's SECOND question at Phase 1 — the state table.

        `draft` + `endedAt` is row-less (`draft` means planned and NOT OPENED), and
        the DOOR refuses it. Phase 1 must too, or `ingest` commits the point items
        and then raises in step 3 — the partial-mutation class this arm exists to
        prevent. The CONTROL on the same fixture is the legal row: `live` +
        `endedAt` is *concluded*, which since #15195 needs no `outcome` field (a
        selection is `selectedIn` edges, and zero of them is a real state).
        """
        illegal = sdk._validate_bundle({
            "points": [{"content": "must-not-commit"}],
            "entities": [{"ref": "e1", "type": "event", "name": "DecisionEnded",
                          "eventKind": "decision", "status": "draft",
                          "endedAt": "2026-12-03T00:00:00Z"}],
        })
        assert illegal, (
            "a `decision` item with no row in the state table passed Phase 1 — "
            "ingest would then raise with the point already committed")

        legal = sdk._validate_bundle({
            "points": [{"content": "must-not-commit"}],
            "entities": [{"ref": "e1", "type": "event", "name": "DecisionDone",
                          "eventKind": "decision", "status": "live",
                          "endedAt": "2026-12-03T00:00:00Z"}],
        })
        assert legal == [], legal

    def test_the_type_is_resolved_the_way_its_writer_resolves_it(self, sdk):
        """Review cycle 8/9 — CONTENT, in both directions, since that is the rule.

        `ingest` and `create_entity` route with `(type or "").strip().lower()`, and
        `str.strip` builds a PLAIN `str` from a subclass's CONTENT — no `__str__`
        is consulted anywhere on that path. So this arm must read the content too,
        and asking the UNION of renderers here would refuse an item the writer
        files as an `:Object` (an over-block with a wrong diagnosis: measured,
        review cycle 9 P2, where `content="object", __str__="event"` got a
        violation and the same item landed via `create_entity`). The LABEL is the
        two-renderer name — the API arms are right to ask the union there — but
        the TYPE is a content string, and one rule per side is what keeps this arm
        from disagreeing with the door it mirrors.

        ⛔ #15147 moved the EVENT item's value to `outdated` (the four lifecycle
        words are writable now); the `:Object` items keep `superseded`, which is
        legal for them — so the two directions are still told apart by the arm the
        item reaches, not by the value.
        """
        class Lie(str):
            def __str__(self):
                return "harmless"

        class Reverse(str):
            def __str__(self):
                return "event"

        refused_event = {
            "points": [{"content": "must-not-commit"}],
            "entities": [{"type": Lie("event"), "name": "ContentEvent",
                          "eventKind": "deployment", "status": "outdated"}],
        }
        assert sdk._validate_bundle(refused_event), (
            "content='event' passed Phase 1 — step 3 routes it to the :Event door")

        object_by_content = {
            "points": [{"content": "must-not-commit"}],
            "entities": [{"type": Lie("object"), "name": "ContentObject",
                          "objectKind": "core:rule", "status": "superseded"}],
        }
        assert sdk._validate_bundle(object_by_content) == [], (
            "Phase 1 refused an :Object the writer files by content")

        renders_as_event = {
            "points": [{"content": "must-not-commit"}],
            "entities": [{"type": Reverse("object"), "name": "RenderOnly",
                          "objectKind": "core:rule", "status": "superseded"}],
        }
        assert sdk._validate_bundle(renders_as_event) == [], (
            "Phase 1 refused an :Object because of a __str__ the writer never calls")

    def test_the_writer_resolves_the_type_by_content_too(self, sdk):
        """Review cycle 12, P1 — the WRITER's own read called the subclass's `strip`.

        `_item_type_text` fixed the arms; `ingest` step 3 still ran
        `(item.pop("type") or "").strip().lower()`, a virtual dispatch. So
        `class LieStrip(str): def strip(self): return "event"` with content
        `object` was an `:Object` to Phase 1 and an `:Event` to the writer:
        measured, `_validate_bundle` returned `[]` and `ingest` raised with one
        point ALREADY committed — the half-commit this issue closes, reached
        through the one read the round did not convert. Both directions.
        """
        class LieStrip(str):
            def strip(self, *a, **k):
                return "event"

        class LieStripReverse(str):
            def strip(self, *a, **k):
                return "object"

        before = sdk._get_proj().g.query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0]
        bundle = {"points": [{"content": "writer-strip"}],
                  "entities": [{"type": LieStrip("object"), "name": "StripObj",
                                "objectKind": "core:rule",
                                "status": "superseded"}]}
        assert sdk._validate_bundle(bundle) == [], (
            "Phase 1 and the writer must read the same content")
        sdk._ingest(bundle)
        after = sdk._get_proj().g.query(
            "MATCH (n:Point) RETURN count(n)").result_set[0][0]
        assert after == before + 1, "the :Object ingest did not land"

        refused = {"points": [{"content": "must-not-commit"}],
                   "entities": [{"type": LieStripReverse("event"),
                                 "name": "StripEvt",
                                 "eventKind": "deployment",
                                 "status": "outdated"}]}
        assert sdk._validate_bundle(refused), (
            "content 'event' with a `strip()` that says 'object' passed Phase 1 "
            "- a refused status on an :Event is not writable")

    def test_every_phase_1_arm_resolves_the_type_by_content(self, sdk):
        """Review cycle 10, P1 — the rule is per-ARM, and four arms still used `str()`.

        The Event arm above was fixed first and the other arms kept comparing
        `str(item.get("type") or "")`, i.e. the `__str__` RENDERING. Measured: a
        `:Subject` item whose content is `subject` and whose `__str__` is
        `harmless` passed Phase 1, and `ingest` then raised in step 3 with one
        point ALREADY committed — the #2422/#7925 partial-mutation class this
        arm exists to prevent, reached through a different label. Each tuple is
        (item, why the writer treats it as an item of that label).
        """
        class Lie(str):
            def __str__(self):
                return "harmless"

        cases = (
            ({"type": Lie("subject"), "name": "LieSubject",
              "subjectKind": "organization", "status": "dead"},
             "the Subject vocabulary arm: content 'subject', renders 'harmless'"),
            ({"type": Lie("object"), "name": "LieObject",
              "objectKind": "core:rule", "status": "superseded"},
             "the Object/Event mint arm: content 'object', renders 'harmless'"),
        )
        # ⛔ The DEPTH the arm reads the status at is decided by the SAME
        # resolution (`_item_flatten_depth`), so a rendering there re-opened the
        # defect one level down: measured, `props.props.status='dead'` under a
        # `Lie("subject")` returned ZERO violations while the writer folded two
        # levels and stored the value — the same half-commit, one key deeper.
        deep = {"points": [{"content": "must-not-commit"}],
                "entities": [{"type": Lie("subject"), "name": "DeepLie",
                              "subjectKind": "organization",
                              "props": {"props": {"status": "dead"}}}]}
        assert sdk._validate_bundle(deep), (
            "a nested `props.props.status` was read at the wrong DEPTH — "
            "Phase 1 passed and step 3 would raise with the point committed")

        for item, why in cases:
            bundle = {"points": [{"content": "must-not-commit"}],
                      "entities": [item]}
            violations = sdk._validate_bundle(bundle)
            # `:Object` has a lifecycle so a legal word is fine for it; what must
            # hold for BOTH is that the arm SAW the item at all — a `__str__`-only
            # read skips it silently, and that silence is the bug.
            if str.__str__(item["type"]) == "subject":
                assert violations, (
                    f"{why}: the item passed Phase 1 and step 3 would then raise "
                    "with the points already committed")
            else:
                assert violations == [], (
                    f"{why}: Phase 1 refused an :Object the writer files by content")

    def test_create_entity_resolves_the_type_by_content_too(self, sdk):
        """The DOOR argument, not just the bundle item (`create_entity(type=…)`).

        Review cycle 13 measured this read unpinned: reverting `t =
        _type_text(type)` to the bound `(type or "").strip().lower()` left 290
        tests green while `create_entity(LieStrip("object"), …, status=
        "superseded")` flipped from an accepted `:Object` (it HAS a lifecycle)
        to a refusal, because the subclass's `strip()` said `event`.
        Both directions are asserted, and the node's label is, so a pass cannot
        come from the write merely being refused.
        """
        class LieStrip(str):
            def strip(self, *a, **k):
                return "event"

        node = sdk.create_entity(LieStrip("object"), "StripCreated",
                                 objectKind="core:rule",
                                 status="superseded")["node"]
        labels = sdk._get_proj().g.query(
            "MATCH (n {id:$id}) RETURN labels(n)",
            params={"id": node["id"]}).result_set[0][0]
        assert "Object" in labels and "Event" not in labels, (
            f"the door argument was routed by a `strip()` override: {labels}")

    def test_the_endpoint_arms_resolve_the_type_by_content(self, sdk):
        """Review cycle 12, P2 — the arm with NO pin was the endpoint arm.

        Reverting all three `_check_endpoints` reads to `str(item.get("type")
        or "").strip().lower()` left the suite green (measured), because nothing
        exercised an endpoint whose item type RENDERS differently from its
        content. One direction is pinned here — a lie RENDERER must not cause a
        false "must be a ... endpoint" refusal, which is the failure this arm
        produced. The `strip()` direction is NOT observable at this arm (measured:
        identical violations with and without the override), and the writer-side
        rule is pinned by `test_the_writer_resolves_the_type_by_content_too`.
        """
        class Lie(str):
            def __str__(self):
                return "harmless"

        bundle = {
            "points": [{"ref": "p1", "content": "endpoint claim"}],
            "entities": [{"ref": "s1", "type": Lie("subject"),
                          "name": "EndpointSubject",
                          "subjectKind": "organization"}],
            "connections": [{"from": "s1", "to": "p1",
                             "operator": "IMPL"}],
        }
        assert sdk._validate_bundle(bundle) == [], (
            "the endpoint arm refused a Subject endpoint over a __str__ the "
            "writer never calls")

        # ⛔ No second half here on purpose: a `strip()`-override endpoint case was
        # tried and MEASURED inert — the violation it produced is the `:Subject`
        # vocabulary arm's and a plain-`str` control produced the identical one, so
        # it pinned a different arm (review cycle 13). The writer-side `strip()` is
        # pinned by `test_the_writer_resolves_the_type_by_content_too`.

    def test_a_lifecycle_word_event_item_is_NOT_a_violation(self, sdk):
        """⛔ FLIPPED under #15147 (was `test_a_non_terminal_event_item_is_a_
        violation`).

        #13100 refused `scheduled` (and `live`) at the door, so Phase 1 had to
        refuse them too. The reversal makes the four words writable, so Phase 1
        must now call the same bundle CLEAN — an arm that still refused it would
        be the over-rejection class (#7925), and would block every decision
        bundle ingest writes.
        """
        assert sdk._validate_bundle({
            "entities": [{"ref": "e1", "type": "event", "name": "Live",
                          "eventKind": "deployment", "status": "live"}],
        }) == [], "a lifecycle word on an Event item passed Phase 1 as a violation"
        # …and the refused words are still refused, so the flip is not a blanket
        # "the Event arm is gone".
        assert sdk._validate_bundle({
            "entities": [{"ref": "e1", "type": "event", "name": "Sched",
                          "eventKind": "deployment", "status": "scheduled"}],
        }), "a non-lifecycle Event status passed Phase 1"

    def test_an_object_item_with_a_terminal_status_is_not_a_violation(self, sdk):
        """`:Object` has a lifecycle — its writer stores the value."""
        assert sdk._validate_bundle({
            "entities": [{"ref": "o1", "type": "object", "name": "PolicyV2",
                          "objectKind": "core:rule", "status": "superseded"}],
        }) == []

    @pytest.mark.parametrize("label", ["object", "subject"])
    def test_a_null_status_item_is_not_a_phase_1_violation(self, sdk, label):
        """`status: null` is the DELETE sentinel, not a word (#11824 S0 review P2).

        Both write doors this Phase-1 arm exists to agree with exempt `None`
        (`create_entity`: `if _lifecycle_value is not None`; `_update_entity`:
        `if _np_status is not None`), because `_sanitize_props` documents `None`
        as the removal form — and this PR's own
        `test_an_explicit_None_is_still_the_documented_status_DELETE` proves
        `create_entity("object", …, status=None)` stores.

        The arm asked the vocabulary question about EVERY item that DECLARES a
        status, and a `null` DOES declare it, so this bundle was refused with a
        message claiming the writer "refuses it mid-write" — false for this
        value, and over-rejection is the direction this arm's own history says
        was fixed once already. Mutant that reddens: delete the
        `if own_status is None: continue` arm in `sdk._validate_bundle`.
        """
        item = {"ref": "n1", "type": label, "name": "NullStatusItem",
                "status": None}
        if label == "object":
            item["objectKind"] = "core:rule"
        else:
            item["subjectKind"] = "organization"
        assert sdk._validate_bundle({"entities": [item]}) == [], (
            "a `status: null` item was refused at Phase 1 although both write "
            "doors store it as a property DELETE")
        # CONTROL: the arm still REFUSES what the doors refuse, so the
        # exemption is the delete sentinel and not the whole axis.
        assert sdk._validate_bundle({"entities": [dict(item, status="banana")]}), (
            "the arm stopped refusing an undeclared word — the exemption is "
            "wider than the delete sentinel")

    @pytest.mark.parametrize("status", [42, 3.5, True])
    def test_a_persistable_non_string_status_is_a_phase_1_violation(
            self, sdk, status):
        """Review cycle 6, P1 — the TYPE dimension of the same door.

        `refuse_event_lifecycle_state` refuses a PERSISTABLE non-string status,
        because an int would otherwise store a status no reader can name. Phase 1
        did not mirror that dimension, so this bundle passed validation and raised
        in step 3 with the point already committed (`phase1: []` then
        `ValueError`, point count 0 → 1).
        """
        bundle = {
            "points": [{"content": "must-not-commit"}],
            "entities": [{"ref": "e1", "type": "event", "name": "BadType",
                          "eventKind": "deployment", "status": status}],
        }
        violations = sdk._validate_bundle(bundle)
        assert violations, (
            f"status={status!r} passed Phase 1 — ingest would then raise "
            "mid-write with the point already committed")
        assert any("must be a plain string" in v["message"] for v in violations)

    @pytest.mark.parametrize("status", [{"a": 1}, {"a": {"b": []}}])
    def test_a_non_persistable_status_is_also_refused(self, sdk, status):
        """A map is not a spelling.

        Under #11825's value-based boundary a map no writer keeps was accepted
        and dropped — the "accepted and half-honoured" shape #11825 itself
        records. The door now refuses it by TYPE, so Phase 1 does too; no value
        escapes the vocabulary rule.
        """
        assert sdk._validate_bundle({
            "entities": [{"ref": "e1", "type": "event", "name": "Drop",
                          "eventKind": "deployment", "status": status}],
        }), "a non-persistable Event status passed Phase 1"

    @pytest.mark.parametrize("status", [{1, 2}, b"raw", bytearray(b"raw")])
    def test_a_status_no_journal_can_encode_is_a_phase_1_violation(
            self, sdk, status):
        """Non-persistable is not enough — the value must survive ALL writers.

        Measured (review cycle 3, P2): with only the fold's filter asked, these
        passed validation and then raised a bare `TypeError: Object of type
        bytes is not JSON serializable` inside the record append, with ingest's
        earlier steps already committed. Phase 1 mirrors the refusal instead, so
        the caller gets a diagnosis before anything is written.
        """
        violations = sdk._validate_bundle({
            "entities": [{"ref": "e1", "type": "event", "name": "Unencodable",
                          "eventKind": "deployment", "status": status}],
        })
        assert violations, f"status={status!r} passed Phase 1"
        assert any("must be a plain string" in v["message"] for v in violations)

    def test_phase_1_refuses_an_aliased_key_the_door_would_refuse(self, sdk):
        """Review cycle 6, P1 — the Phase-1 readers hashed the literal name.

        `_item_prop_at_depth` read `if key in cur`, so a rendered-alias
        `status`/`outdated` key passed Phase 1 while the write door refused it:
        Phase 1 said clean, `ingest` committed the earlier items, then step 3
        raised — the partial-mutation class the arm exists to close. Both the
        alias-vs-nested-prop precedence and the `outdated` pair are pinned here.
        """

        class _KeyStat(str):
            def __str__(self):
                return "status"

        class _KeyOutdated(str):
            def __str__(self):
                return "outdated"

        base = {"ref": "e1", "type": "event", "name": "A",
                "eventKind": "deployment"}
        # (0) the SAME key at both levels: `_coerce_props` fills absent keys from
        # the nested map, so the TOP-LEVEL value wins — a top refused word is a
        # violation…
        assert sdk._validate_bundle({"entities": [
            {**base, "status": "outdated", "props": {"status": "live"}},
        ]}), "the door refuses the top-level refused word; Phase 1 must too"
        # …and a top LEGAL word SHADOWS the nested refused one exactly as the
        # writer shadows it. #15147 makes this observable (both words used to be
        # refused, so the precedence could not be told apart from "the arm read
        # the nested scope too").
        assert sdk._validate_bundle({"entities": [
            {**base, "status": "live", "props": {"status": "outdated"}},
        ]}) == [], ("the top-level `live` shadows the nested word the writer never "
                    "reads — Phase 1 must not refuse a bundle the writer lands")
        # (a) an aliased refused word plus a nested legal one: the door sees BOTH
        # declarations and refuses, so Phase 1 must too.
        assert sdk._validate_bundle({"entities": [
            {**base, _KeyStat("x"): "outdated", "props": {"status": "live"}},
        ]}), "the door refuses this bundle; Phase 1 must not call it clean"
        # (b) the aliased server-managed flag.
        assert sdk._validate_bundle({"entities": [
            {**base, _KeyOutdated("x"): True},
        ]}), "the entity write refuses the flag; Phase 1 must too"

    def test_an_unhashable_state_op_does_not_escape_as_a_type_error(self, sdk):
        """Review cycle 6, P3 — `op` was tested for set membership untyped.

        An unhashable `op` raised a bare `TypeError: unhashable type` out of
        `emit_belief` — the un-named 500-class the eager refusal exists to
        replace with a diagnosis. The value is outside this PR's surface (it is
        the `op` field, not `status`), so the pin is only that it no longer
        escapes as a `TypeError`. (#15147 moved the state value to `outdated`, so
        the record is refused for the status too — the assertion is unchanged.)
        """
        eid = _event(sdk, name="BadOp")
        _log = EventLog(os.path.join(sdk._test_root, "badop.jsonl"))
        api = EventAPI(_log, initiated_by="user", projection=sdk._get_proj())
        try:
            api.emit_belief("EntityMutated", id=eid, label="Event",
                            op=["restatus"], state={"status": "outdated"})
        except TypeError as exc:  # pragma: no cover - the regression
            pytest.fail(f"bare TypeError escaped the state-op gate: {exc}")
        except ValueError:
            pass  # a named refusal is fine
        assert "status" not in _props(sdk, eid)

    def test_phase_1_reads_the_value_and_the_key_the_way_the_door_does(self, sdk):
        """Review cycle 5, P1/P2 — the arm must give the DOOR's answer.

        It read the literal key and tested the raw value, so a ``str`` SUBCLASS
        value (or a subclass/bytes key naming ``status``) produced ZERO
        violations while the door refused it: Phase 1 said clean, ``ingest``
        committed the point, and step 3 raised — the half-commit this arm exists
        to prevent (measured: `phase1: []` then ``ValueError``, points 0 -> 1).
        And ``status: None`` is the DOCUMENTED clear route the door ACCEPTS, so
        flagging it was this file's own over-rejection class (#7925).

        #15147 moved the value to `outdated` (a refused word, same shape).
        """

        class _HashLiar(str):
            def __hash__(self):
                return 0

        base = {"ref": "e1", "type": "event", "name": "A",
                "eventKind": "deployment"}
        for label, item in (
                ("subclass value", {**base, "status": _HashLiar("outdated")}),
                ("subclass key", {**base, _HashLiar("status"): "outdated"}),
                ("bytes key", {**base, b"status": "outdated"}),
        ):
            violations = sdk._validate_bundle({"entities": [item]})
            assert violations, f"{label} passed Phase 1 but the door refuses it"
        assert sdk._validate_bundle({
            "entities": [{**base, "status": None}],
        }) == [], "`status: None` is the documented clear route; the door accepts it"

    def test_every_connection_shape_still_gets_a_diagnosis(self, sdk):
        """COVERAGE is pinned, not the message count (review cycle 5 P1).

        The arm must fire for EVERY shape that ends up writing a refused
        `:Event` in step 3 — and one shape it must not miss is a connection the
        OTHER Event arm never inspects: that one runs only for a DIRECT-route
        connection carrying an `operator`, so `reify: true` and
        `relation: …` connections reach step 3 unguarded if this arm defers to
        them (measured: a deferring revision produced ZERO violations for both
        shapes, so `ingest` committed the point and then raised mid-write — the
        #2422/#7925 class this arm exists to prevent). A repeated message on the
        direct-operator shape is the accepted cost, exactly as the `:Subject`
        vocabulary arm next door accepts it.
        """
        item = {"ref": "evt", "type": "event", "name": "Launch",
                "eventKind": "sessionCaptured", "status": "outdated"}
        point = {"ref": "pX", "kind": "statement", "content": "must-not-commit"}
        object_item = {"ref": "o", "type": "object", "name": "Delta"}
        shapes = {
            "operator": {"from": "evt", "to": "o", "operator": "IMPL"},
            "reify": {"from": "evt", "to": "o", "operator": "IMPL",
                      "reify": True},
            "relation": {"from": "evt", "to": "o",
                         "relation": "extractedFrom"},
            "to-list": {"from": "evt", "to": ["o"], "operator": "IMPL"},
        }
        for name, conn in shapes.items():
            bundle = {"points": [dict(point)],
                      "entities": [dict(item), dict(object_item)],
                      "connections": [conn]}
            msgs = [v["message"] for v in sdk._validate_bundle(bundle)]
            assert msgs, f"the {name!r} shape produced NO violation — step 3 would half-commit"
            assert any("declares status 'outdated'" in m for m in msgs), (name, msgs)
        # …and the unreferenced shape, which no connection arm can ever see.
        alone = {"points": [dict(point)], "entities": [dict(item)]}
        assert any("declares status 'outdated'" in m
                   for m in (v["message"] for v in sdk._validate_bundle(alone))), (
            "an unreferenced refused Event item passed Phase 1")

    def test_the_violation_names_EVERY_declaration_when_one_masks_another(
            self, sdk):
        """Conflict-sweep lane F, P3 — the message rendered `_status_values[-1]`.

        The arm tests EVERY declaration for a refusal (an `any`), because the
        writer applies every key of the map and two keys can both render to
        `status` — but it rendered the LAST value. When the last declaration is a
        LEGAL one, the message indicted that legal value and then advised the
        caller to pass it, while the offending declaration never appeared — the
        one datum the repair needs. Measured before the fix, with an item
        declaring `superseded` and, via the liar key below, `live`: "declares
        status 'live' for an :Event … use a non-terminal value".

        #15147 flipped the value roles: the refused declaration is `outdated` and
        the LEGAL masking one is `live`, which is the shape that actually reaches
        the bug now — the message must still name BOTH, because the caller has to
        drop the refused one and the `live` one was never the fault.
        """
        class SaysStatus(str):
            """Content is distinct; only `str()` renders to `status`.

            Two DISTINCT dict keys, both filed under `status` by one renderer or
            the other — the shape the eager `_event_state_key_names` union exists
            to catch.
            """

            def __str__(self):
                return "status"

        item = {"ref": "evt", "type": "event", "name": "Launch",
                "eventKind": "sessionCaptured", "status": "outdated"}
        item[SaysStatus("harmless")] = "live"    # the MASKING, legal value
        bundle = {"points": [{"ref": "pX", "kind": "statement",
                               "content": "must-not-commit"}],
                  "entities": [item]}
        msgs = [v["message"] for v in sdk._validate_bundle(bundle)]
        assert msgs, "the masked item passed Phase 1 entirely"
        event_msg = [m for m in msgs if "for an :Event" in m]
        assert event_msg, msgs
        assert any("'outdated'" in m for m in event_msg), (
            "the message must NAME the declaration that failed", event_msg)
        # The masking declaration is legal now, and is still rendered — that is
        # the datum that tells the caller which key to keep.
        assert any("'live'" in m for m in event_msg), event_msg


# ── T5: no over-block on the other labels ───────────────────────────────────

class TestTheGuardDoesNotOverBlock:
    """The Event guard is about :Events; it must not narrow the other labels.

    ⛔ #12592 narrowed ONE thing these cases touch: a bare
    ``status='superseded'`` is refused on ``:Point``, ``:Object`` and ``:Subject``
    — the three non-Event knowledge labels (ONTOLOGY §4.3: the word names its
    successor) — so the `superseded` control names its partner. ⚠️ An ``:Event``
    is EXEMPT: #15147 governs its lifecycle, where `superseded` + `endedAt` is a
    legal row, and `tortoise/sdk.py::_assert_supersession_names_a_successor`
    carries no Event arm.

    The witness is in `TestTheUpdateDoor`, and it is the bare word:
    `test_a_lifecycle_word_is_ACCEPTED_on_an_event[superseded]` writes
    `superseded` on a deployment `:Event` with no partner, and it LANDS. ⛔ NOT a
    witness for this rule: `test_a_legacy_terminal_event_can_still_be_repaired`
    writes `deprecated`, and the guard's body returns immediately for every word
    but `superseded` (`sdk.py`,
    `if status_word is not None and status_word != _SUPERSEDED_STATUS:` …
    `return`), so that case would pass byte-identically if the guard grew an
    Event arm.

    The #11825 question is unchanged: the label still takes a terminal status, it
    is only the partnerless spelling that stopped landing.
    """

    def test_a_point_still_takes_a_terminal_status(self, sdk):
        pid = sdk._create_point("statement", "a claim", status="live")["id"]
        sdk.update_knowledge(pid, status="superseded",
                          supersededBy="the successor")
        row = sdk._get_proj().g.query(
            "MATCH (n:Point {id:$id}) RETURN n.status", params={"id": pid}
        ).result_set
        assert row[0][0] == "superseded"

    def test_a_point_still_refuses_an_undeclared_status(self, sdk):
        """The Point door validates through the SHARED four-word door (#11824 S0),
        which is now the SAME door the :Event arm delegates to (#15147)."""
        pid = sdk._create_point("statement", "a claim", status="live")["id"]
        # #11824 S0: the message comes from `lifecycle_vocabulary`, which every
        # knowledge kind now shares — same refusal, one home, and its third part
        # names the words that ARE accepted.
        with pytest.raises(ValueError, match="not a lifecycle word for :Point"):
            sdk.update_knowledge(pid, status="dead")

    def test_a_subject_still_takes_a_terminal_status(self, sdk):
        """`#1423`'s `:Subject` vocabulary is its own arm and is untouched."""
        sid = sdk.create_entity("subject", "Acme Corp", subjectKind="organization")["node"]["id"]
        sdk.update_knowledge(sid, status="superseded", supersededBy="Acme Corp II")
        row = sdk._get_proj().g.query(
            "MATCH (n:Subject {id:$id}) RETURN n.status", params={"id": sid}
        ).result_set
        assert row[0][0] == "superseded"

    def test_an_object_still_takes_a_terminal_status(self, sdk):
        oid = sdk.create_entity("object", "PolicyV1", objectKind="core:rule")["node"]["id"]
        sdk.update_knowledge(oid, status="superseded", supersededBy="PolicyV2")
        row = sdk._get_proj().g.query(
            "MATCH (n:Object {id:$id}) RETURN n.status", params={"id": oid}
        ).result_set
        assert row[0][0] == "superseded"

    @pytest.mark.parametrize("label", ["Point", "Object", "Subject"])
    def test_a_bare_superseded_is_the_one_terminal_status_refused(self, sdk, label):
        """#12592's delta, pinned HERE beside the case it narrows.

        The non-vacuity control above must not be read as "every terminal word is
        the same": `superseded` is the one the model defines by its partner, so
        it is the one this door refuses without one.
        """
        if label == "Point":
            node = sdk._create_point("statement", "bare", status="live")["id"]
        elif label == "Object":
            node = sdk.create_entity("object", "BarePolicy",
                                     objectKind="core:rule")["node"]["id"]
        else:
            node = sdk.create_entity("subject", "Bare Team",
                                     subjectKind="organization")["node"]["id"]
        with pytest.raises(ValueError, match="no successor"):
            sdk.update_knowledge(node, status="superseded")
        row = sdk._get_proj().g.query(
            "MATCH (n {id:$id}) RETURN n.status", params={"id": node}
        ).result_set
        assert row[0][0] != "superseded"

    def test_a_legacy_terminal_event_can_still_be_repaired(self, sdk):
        """The repair route survives — and #15147 ADDS one.

        A pre-#15147 head (or raw Cypher) can leave a word on an Event that no
        door mints any more — `outdated` here. Two repairs exist and both are
        pinned: a refused legacy word can be REPLACED by one of the four
        (`deprecated`, the word `outdated`'s first repair names), and
        ``status=None`` CLEARS it — the documented un-mark route, which an
        allowlist-only guard would have made permanent for existing data
        (PLAN-VERIFY round 1, finding 7).

        ⛔ FLIPPED IN PART under #15147: the #13100 revision of this test asserted
        that *no* value could be written again. The reversal makes the four words
        writable, so the assertion is that the REFUSED word still cannot be and
        the legal one can.
        """
        eid = _event(sdk, name="Legacy")
        _legacy_status(sdk, eid, "outdated")
        assert _props(sdk, eid).get("status") == "outdated"
        # the legacy word itself can never be written again…
        with pytest.raises(ValueError, match="was refused"):
            sdk.update_knowledge(eid, status="outdated")
        assert _props(sdk, eid)["status"] == "outdated"
        # …but the row can be brought onto the vocabulary, and then cleared
        sdk.update_knowledge(eid, status="deprecated")
        assert _props(sdk, eid)["status"] == "deprecated"
        sdk.update_knowledge(eid, status=None)
        assert "status" not in _props(sdk, eid)

    def test_the_whole_terminal_vocabulary_is_a_subset_of_the_point_vocabulary(self):
        """Documents the boundary: the READ vocabulary is wider than the WRITE one.

        `TERMINAL_EXCLUDED_STATUSES` is the READ vocabulary; `POINT_STATUS_VALUES`
        is the WRITE one, and #11824 S0 made the read set strictly WIDER than the
        write set — deliberately (#2977): stored rows keep whatever they hold (no
        backfill), so `retracted`/`outdated`/`archived` still read as dead while no
        door can mint them any more. `deprecated` used to be the single member
        outside the write set; it is now IN it, which is the reversal S0 records.
        #15147 adds nothing here — an `:Event` shares the same four words, so the
        read set's extra three are still exactly the legacy spellings.
        """
        extra = TERMINAL_EXCLUDED_STATUSES - POINT_STATUS_VALUES
        assert extra == {"retracted", "outdated", "archived"}
        # …and the door's treatment of each is NOT uniform, which is the point of
        # the three words being different: `retracted`/`archived` are DECLARED
        # SYNONYMS (stored as `deprecated`, silently), while `outdated` is
        # REFUSED because it names a CHOICE — the two endings differ, and the
        # caller is the only one who knows which happened.
        from tortoise.lifecycle_vocabulary import read_caller_status
        for synonym in ("retracted", "archived"):
            assert read_caller_status(synonym) == "deprecated", synonym
        # ⛔ `match="deprecated"` was NOT discriminating (#13143 review, finding
        # 3): `_ACCEPTED_FORMS` quotes all four words into EVERY refusal, so the
        # generic fall-through satisfied it and deleting the `outdated` arm
        # shipped green. Only `_OUTDATED_REPAIR` names the two words it collapses
        # and the successor route that makes the refusal performable.
        with pytest.raises(ValueError, match=r"supersededBy.*supersede_point") as exc:
            read_caller_status("outdated")
        assert "TWO different lifecycle words" in str(exc.value), str(exc.value)
