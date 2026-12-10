"""#15147 S10 — the numbers a decision saw, written when it concludes.

The design of record is
``docs/plans/2026-12-03-decision-process-and-options.md`` §6. Its requirement is
narrow and easy to satisfy in the wrong way, so each test asserts a GRAPH fact
rather than a reply field:

  * **one reading per option, in the goal-measurement shape** — value + unit +
    as-of + ``:Source`` + basis, appended (never edited), readable through the
    doors that already exist;
  * **the basis distinguishes a DERIVED number from a committed echo** — the one
    thing a stored number cannot say by itself, and the reason the basis exists;
  * **no close record for a decision that ended without a selection** — there is
    no winner, so there is nothing to name one with;
  * **nothing stored as ``n.confidence``** and **nothing aggregated** — the
    reading is the record and the decision keeps only its menu and its edges;
  * **a non-``:Object`` option is still linked**, by the predicate that can
    address it. ``aboutObject`` on a Point resolves to NOTHING at the write door
    (the #3586 handle arm), so a label-blind writer would lose the link and look
    identical to a working one.

Run: ``uv run python tools/test_lane.py run -- tests/test_15147_close_readings.py``
"""
from __future__ import annotations

import pytest

from tortoise import decision_readings
from tortoise.goal_judgement import latest_readings
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def sdk(tmp_path):
    """A real SDK over an embedded graph WITH a JSONL journal (writes emit)."""
    client = TortoiseSDK(str(tmp_path / "close.db"),
                         event_log_path=str(tmp_path / "journal.jsonl"))
    try:
        yield client
    finally:
        client.close()


def _graph(sdk):
    return sdk._get_proj().g


def _event(sdk, event_id):
    rows = _graph(sdk).ro_query(
        "MATCH (e:Event) WHERE e.id = $i OR e.eventId = $i "
        "RETURN properties(e) LIMIT 1", params={"i": event_id}).result_set
    return rows[0][0] if rows else {}


def _close(sdk, decision_id):
    return {row["optionId"]: row
            for row in decision_readings.stored_close_readings(sdk, decision_id)}


def test_a_concluded_decision_records_one_reading_per_option(sdk):
    """The close record IS the ranking: value, unit, as-of, source, basis.

    ⛔ THE AS-OF IS THE DECISION'S OWN ``endedAt``, not the write clock: a reading
    taken "at close" is dated by the close, and two clocks would let a re-run
    look like a later measurement of a changed graph.
    """
    filed = sdk.write_question(["JSON", "YAML", "TOML"],
                               ["JSON is everywhere"], 1)
    decision_id = filed["decision_id"]
    ended_at = _event(sdk, decision_id).get("endedAt")
    assert ended_at

    rows = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(rows) == 3, "one reading per option, and no aggregate row"
    assert {row["optionId"] for row in rows} == set(filed["option_ids"])

    ranking = {row["option_id"]: row
               for row in sdk._rank_options(decision_id)["options"]}
    for row in rows:
        option_id = row["optionId"]
        assert row["eventKind"] == decision_readings.READING_EVENT_KIND
        assert row["decisionId"] == decision_id
        # The number is the ranking's number, not a second calculation — to
        # within float noise: a LATER `_rank_options` over the graph this close
        # just added to re-runs the iteration and settles a few ULPs apart. That
        # is precisely why the reading is pinned instead of re-derived: the close
        # record is the number AS OF the close, and a fresh one is a different
        # calculation (design §6's staleness argument, one direction over).
        assert row["value"] == pytest.approx(ranking[option_id]["confidence"],
                                             abs=1e-9)
        assert row["unit"] == decision_readings.CONFIDENCE_UNIT
        assert row["startedAt"] == ended_at
        # ⛔ THE BASIS, per reading: which state the calculation stood on.
        assert row["readingBasis"] == "scenario"
        assert row["readingBasisNode"] in ("scenario", "scenario-committed")
        assert "readingBasisEpVersion" in row
        assert row["readingBasisScopeKey"]
        # ⛔ No rank and no role are stored — both are DERIVED (`_rank_options`
        # re-derives the order, `participation_roles` derives the role from the
        # menu/selection edges). A stored copy is a cache that can only disagree.
        assert "rank" not in row
        assert "role" not in row

    # ⛔ NOTHING AGGREGATED: the decision itself carries no number to sum.
    decision_props = _event(sdk, decision_id)
    for absent in ("value", "unit", "confidence", "score"):
        assert absent not in decision_props


def test_the_basis_tells_a_derived_number_from_a_committed_echo(sdk):
    """Two options, two DIFFERENT answers, and the marker says which is which.

    The chosen option carries an ``IMPL`` factor (from the decision's own
    evidence), so the scenario DERIVES its number and reports ``scenario``; the
    option nothing reaches keeps the graph's committed belief and reports
    ``scenario-committed``. ⛔ That second number is a real answer, but it is not
    a computed one — and a reader who cannot tell them apart has an audit trail
    of numbers with no idea which of them the calculation actually produced.
    """
    filed = sdk.write_question(["supported", "untouched"],
                               ["the supported one has a reason"], 0)
    decision_id = filed["decision_id"]
    rows = _close(sdk, decision_id)
    chosen = rows[filed["outcome"]]
    other_id = next(oid for oid in filed["option_ids"] if oid != filed["outcome"])

    assert chosen["readingBasisNode"] == "scenario", (
        "the option the evidence IMPL reaches must be DERIVED, not echoed — "
        "which is only true because the evidence is written BEFORE the close")
    assert rows[other_id]["readingBasisNode"] == "scenario-committed"
    # ⚠️ Their VALUES may legitimately coincide, and this fixture's do: an
    # evidence statement with no baseline of its own carries the 0.5 prior, and a
    # factor from a 50/50 source moves nothing. The marker is the distinction that
    # matters here; two genuinely different numbers are
    # `test_two_options_record_two_different_numbers`.


def test_two_options_record_two_different_numbers(sdk):
    """The readings carry the ranking's per-option numbers, not one value N times.

    A Point option carries a stored prior of its own (`set_point_baseline` is
    Point-only, #9063), so the two options stand at different beliefs and the
    close records two different numbers. ⛔ Per-option numbers with NO aggregate
    row: the decision itself carries nothing to sum (#11934).
    """
    confident = sdk._create_point("statement", "the well-supported candidate")
    sdk._set_point_baseline(confident["id"], 9, 1, source="set-by-author")
    unbacked = sdk._create_point("statement", "the unresearched candidate")
    filed = sdk.write_question(["confident", "unbacked"], [], 0,
                               option_entities=[confident["id"], unbacked["id"]])

    rows = _close(sdk, filed["decision_id"])
    assert len(rows) == 2
    assert rows[confident["id"]]["value"] > rows[unbacked["id"]]["value"]


def test_a_number_the_arm_could_not_compute_still_gets_a_reading(sdk):
    """An ended claim is not computable — and the READING says so, not nothing.

    Dropping the row would make "we weighed two and could number one"
    indistinguishable from "we weighed one" (the silent-bound class), so the
    reading is written with **no value** and ``not-computed``.
    """
    ended = sdk._create_point("statement", "candidate already retired")
    # `retract_point`, not `status='superseded'`: a Point retired with no
    # successor is 'retracted', and the state table refuses the other spelling
    # (a supersession must name what replaced it). Either way the claim is ENDED,
    # and an ended claim is what the scenario arm may not compute (#2422).
    sdk._retract_point(ended["id"])
    live = sdk._create_object("candidate still standing", objectKind="WorkItem",
                              status="draft")
    filed = sdk.write_question(["retired", "standing"], [], 0,
                               option_entities=[ended["id"], live["id"]])
    decision_id = filed["decision_id"]

    rows = _close(sdk, decision_id)
    assert len(rows) == 2, "the uncomputable option is recorded, not dropped"
    assert rows[ended["id"]]["readingBasisNode"] == "not-computed"
    assert "value" not in rows[ended["id"]]
    assert "unit" not in rows[ended["id"]]
    assert rows[live["id"]].get("value") is not None


def test_the_reading_is_dated_by_the_epoch_it_stood_on_and_that_goes_stale(sdk):
    """The recorded ``ep_version`` is the discount for staleness — so it must move.

    Design §10.1: confidence is overwritten, never versioned, so a stored number
    is only as current as the epoch it stood on. A basis that never diverges from
    the current epoch would be a label, not a discount.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    recorded = {row["readingBasisEpVersion"]
                for row in decision_readings.stored_close_readings(
                    sdk, decision_id)}
    assert len(recorded) == 1, "one close, one epoch"

    # A write after the close moves the graph on; the readings do NOT follow it.
    sdk._create_point("statement", "something learned after the decision")

    fresh = sdk._rank_options(decision_id)["basis"]["ep_version"]
    assert fresh > max(recorded), (
        "the graph's epoch moved, so the recorded one is now distinguishable "
        "as stale — which is the whole point of recording it")


def test_the_reading_carries_its_source_and_is_readable_from_the_option(sdk):
    """``:Source`` + the goal-measurement reader, both through existing doors.

    The reading is deliberately the SAME shape ``goal_judgement.latest_readings``
    already reads, so the reader serves it through its ``event_kind`` parameter —
    and the ``:Source`` the machine-reading rule (D10) requires is attached by the
    second write the shape needs, then VERIFIED against the graph.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]

    sources = _graph(sdk).ro_query(
        "MATCH (s:Source)-[:references]->(e:Event) "
        "WHERE e.decisionId = $d RETURN s.url", params={"d": decision_id},
    ).result_set
    assert {url for (url,) in sources} == {f"decision:{decision_id}"}
    assert len(sources) == 2, "one source link per reading"

    # ⛔ AND THE SERVED REPLY CARRIES THE RESULT. `write_question` used to discard
    # the selection door's echo, so a close write that failed part-way was
    # invisible from the one surface every caller uses.
    assert filed["close_readings"]["written"] == 2
    assert filed["close_readings"]["reason"] is None

    shown = latest_readings(sdk, filed["outcome"],
                            event_kind=decision_readings.READING_EVENT_KIND)
    assert len(shown) == 1
    assert shown[0].available
    assert shown[0].unit == decision_readings.CONFIDENCE_UNIT
    assert shown[0].started_at == _event(sdk, decision_id)["endedAt"]

    # ⛔ …and a goal judgement cannot pick it up by accident: the default kind is
    # the period measurement, so an option that is also an indicator does not get
    # a `confidence` reading judged against a target in minutes.
    assert latest_readings(sdk, filed["outcome"]) == []


def test_an_ended_decision_with_no_selection_writes_no_close_record(sdk):
    """Called off, or replaced before concluding: there is no winner to name.

    The design ALLOWS per-option readings here but does not require them. This
    writer takes the narrower option, and the reason is a reader's: a reading with
    no conclusion behind it cannot be told from a concluded decision's.
    """
    decision = sdk._create_event("Decision: called off", eventKind="decision",
                                 startedAt="2026-12-01T10:00:00Z",
                                 endedAt="2026-12-01T11:00:00Z",
                                 status="deprecated")
    decision_id = decision.get("eventId") or decision["id"]
    option = sdk._create_object("Candidate nobody chose", objectKind="WorkItem",
                                status="draft")
    sdk._create_edge("consideredIn", option["id"], decision_id)

    result = decision_readings.close_readings(sdk, decision_id)
    assert result["written"] == []
    assert result["reason"] == "ended without a selection"
    assert decision_readings.stored_close_readings(sdk, decision_id) == []
    # …and the option tells no story either: no reading, no winner.
    assert latest_readings(sdk, option["id"],
                           event_kind=decision_readings.READING_EVENT_KIND) == []


def test_a_reissued_selection_writes_nothing_and_a_partial_one_completes(sdk):
    """Presence is tested PER OPTION, so neither duplicate nor half-record stands.

    ⛔ This is the property that makes the close write safe to retry: nothing at
    this head retires a superseded reading (measurement plan §3 row 2 is ⛔), so a
    per-decision yes/no test would either append a second full copy (the repair
    path doubling the record) or declare a half-written record complete (the rest
    silently lost).
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    before = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(before) == 2

    # (a) Re-assert the very same selection — the door's repair path.
    sdk.link_entities("selectedIn", filed["outcome"], decision_id)
    after = decision_readings.stored_close_readings(sdk, decision_id)
    assert {row["eventId"] for row in after} == {row["eventId"] for row in before}

    # (b) A HALF-written record (the shape a mid-loop failure leaves): the retry
    # completes it, writing exactly the missing option and nothing else.
    lost = after[0]["optionId"]
    kept = after[1]["optionId"]
    _graph(sdk).query(
        "MATCH (e:Event {eventId: $i}) DETACH DELETE e",
        params={"i": after[0]["eventId"]})
    completed = decision_readings.close_readings(sdk, decision_id,
                                                 if_absent=True)
    assert [row["option_id"] for row in completed["written"]] == [lost]
    # The option that SURVIVED the partial write is the one reported as skipped;
    # `lost` is the one that was written, so reporting it as skipped would be a
    # false accept.
    assert completed["skipped"] == [kept]
    finished = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(finished) == 2, "the retry completed the record, it did not gap it"


def test_a_reading_whose_source_link_never_landed_is_reported_every_time(sdk):
    """A gap that nothing else can repair is never retired by a retry's silence.

    ``link_source_to_entity`` is a ``MATCH … MERGE`` that answers ``None``, so a
    ``:Source`` link can be absent with no error — and nothing re-issues it for an
    option that already has its reading. So BOTH exits report the gap: the one
    that completes a partial record (which rewrites the missing rows only) and the
    one that finds nothing left to write. A retry that answered "already recorded"
    and nothing else would turn a real gap into a silent one.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    rows = decision_readings.stored_close_readings(sdk, decision_id)
    kept, lost = rows[0], rows[1]

    # A HALF-written record, plus a provenance gap on the row that survived.
    _graph(sdk).query("MATCH (e:Event {eventId: $i}) DETACH DELETE e",
                      params={"i": lost["eventId"]})
    _graph(sdk).query(
        "MATCH (s:Source)-[r:references]->(e:Event {eventId: $i}) DELETE r",
        params={"i": kept["eventId"]})

    completed = decision_readings.close_readings(sdk, decision_id,
                                                 if_absent=True)
    assert [row["option_id"] for row in completed["written"]] == [lost["optionId"]]
    assert completed["provenance_unlinked"] == [kept["eventId"]], (
        "the row the retry did NOT rewrite still carries its gap")

    # …and the fast path (nothing left to write) reports it too.
    _graph(sdk).query(
        "MATCH (s:Source)-[r:references]->(e:Event {eventId: $i}) DELETE r",
        params={"i": kept["eventId"]})
    again = decision_readings.close_readings(sdk, decision_id, if_absent=True)
    assert again["written"] == []
    assert again["reason"] == "already recorded"
    assert again["provenance_unlinked"] == [kept["eventId"]]


def test_about_linked_reads_only_its_own_event(sdk):
    """⛔ ANOTHER reading's ``about*`` edge must not answer for THIS reading.

    ``_about_linked`` asks whether *this* reading carries its link, and a reply
    that reads it from a sibling's edge would retire the gap report the probe
    exists to produce (#15725). Two readings of the SAME option: one wired, one
    created without its ``about*`` edge — the state a no-oped write leaves (the
    ``#3586`` silent-miss arm).

    MEASURED ENGINE MATRIX — the ASSERTION is a red on the engine that has the
    defect, but the fixture below builds an EMBEDDED graph, so no lane can
    observe that red. State that here rather than implying the lane holds a
    guard it does not:

      * **FalkorDB 6.0.1 (graph module 60001)** — the shipped query's ``e.id``
        predicate is DROPPED when no load-bearing ``WITH e`` separates it from
        the following ``MATCH``, so ``e`` binds ANY ``:Event``: an unlinked
        reading answers ``True`` from a sibling's edge. On a MINIMAL two-reading
        repro (one wired, one not) the unbarriered query returns ``count=1`` for
        the unlinked reading (``count=21`` once twenty more events each carry an
        ``about*`` edge to the same option — the count is the FOREIGN edges, so
        it grows by one per extra linked event); with the barrier it returns
        ``0``. Measured both ways on a throwaway 6.0.1 container.
        ⚠️ THIS fixture yields ``2``/``22``, not ``1``/``21``: ``write_question``
        already concludes the decision, and the selection door's
        ``close_readings`` lands one linked close reading for the selected
        option — so two readings are already wired before this test adds a
        third. The ``1``/``21`` figures are the minimal repro's, not the
        fixture's.
      * **The embedded engine this test actually runs on, plus FalkorDB 4.20.6
        (module 42006) and 6.0.4 (60004)** — the same unbarriered query BINDS
        (``count=0``; measured here by removing the barrier: this test still
        passes), so it is green before and after the fix on every engine the CI
        lanes run. The CI fail-before for the shape is the static rail,
        ``tests/test_relationships_bounded.py::
        test_no_query_loses_its_id_predicate``.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    option_id = filed["option_ids"][0]
    # Two MORE readings of that same option, written through the ordinary door:
    # one lands its `about*` edge, the other carries none.
    linked = sdk._create_event("a reading that landed its link",
                               decision_readings.READING_EVENT_KIND)
    unlinked = sdk._create_event("a reading whose link never landed",
                                 decision_readings.READING_EVENT_KIND)
    linked_id = linked.get("eventId") or linked["id"]
    unlinked_id = unlinked.get("eventId") or unlinked["id"]
    assert sdk._get_proj().create_about_edge(
        linked_id, option_id, "aboutObject", target_label="Object")

    # CONTROL: the probe still answers YES on this event's OWN edge, so a false
    # below cannot come from the edge never landing.
    assert decision_readings._about_linked(sdk, linked_id, option_id) is True
    # THE REGRESSION: the sibling's edge is not this reading's record.
    assert decision_readings._about_linked(sdk, unlinked_id, option_id) is False, (
        "the probe read a SIBLING reading's about* edge as this reading's own — "
        "the id predicate did not bind (#15725)")
    # …and the consumer that exists to report the gap says so.
    assert decision_readings._unlinked_options(
        sdk, {option_id: unlinked_id}) == [option_id]


def test_the_deliberation_window_never_inverts(sdk):
    """``startedAt <= endedAt`` — the end is stamped by the selection, not before it.

    ⛔ The two ends are written by two different places (the create, and the
    ``selectedIn`` door), so they must agree on ONE spelling: with microseconds on
    one and whole seconds on the other, the end lands *before* the start on every
    call and the record says the deliberation concluded before it opened.
    """
    from datetime import datetime

    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    props = _event(sdk, filed["decision_id"])
    assert props["startedAt"] and props["endedAt"]

    def instant(value):
        """The stored string as an INSTANT — never a string compare.

        ⛔ ``"…04.391759+00:00" <= "…04Z"`` is TRUE byte-wise (``.`` 0x2E sorts
        below ``Z`` 0x5A) while the instant INVERTS, so a lexicographic assertion
        passes on exactly the bug it claims to pin.
        """
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    assert instant(props["startedAt"]) <= instant(props["endedAt"])

    # …and the two ends agree on ONE spelling, which is what makes the comparison
    # above survive a graph read: mixed precisions are how the window inverted.
    assert props["startedAt"].endswith("Z") == props["endedAt"].endswith("Z")


def test_an_option_that_is_not_an_object_is_still_linked(sdk):
    """A Point option gets ``aboutPoint`` — the predicate that can address it.

    ⛔ THIS IS THE TRAP, not a nicety. ``aboutObject`` on a Point id resolves to
    NO entity (``_resolve_entity`` scopes a resolution to the predicate's target
    label), and ``create_entity``'s handle arm then wires NOTHING and raises
    nothing — so a label-blind writer would report a reading whose only link to
    its option does not exist, and every check written against the reply would
    pass.
    """
    first = sdk._create_point("statement", "Ship the smaller thing first")
    second = sdk._create_point("statement", "Ship the bigger thing first")
    filed = sdk.write_question(["small", "big"], [], 0,
                               option_entities=[first["id"], second["id"]])
    decision_id = filed["decision_id"]

    rels = dict(_graph(sdk).ro_query(
        "MATCH (e:Event)-[r]->(o) WHERE e.decisionId = $d "
        "AND type(r) STARTS WITH 'about' RETURN o.id, type(r)",
        params={"d": decision_id}).result_set)
    assert rels == {first["id"]: "aboutPoint", second["id"]: "aboutPoint"}

    rows = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(rows) == 2, "both options are recorded, not just the addressable one"


def test_an_event_option_is_linked_by_the_predicate_that_can_address_it(sdk):
    """An Event option gets ``aboutEvent`` — the fifth carrier, and a DEAD ARM.

    ⛔ THE SECOND TRAP IN THE SAME FAMILY, and the worse one. ``create_entity``
    pops only four carriers (``aboutSubject``/``aboutObject``/``aboutPoint``/
    ``aboutDocument``); ``aboutEvent`` is in ``_META_KEYS``, so passing it as a
    prop is a SILENT DROP — no edge, no property, no error — and the reply still
    said ``unlinked: []``. Measured on the pre-fix head: an Event option's reading
    existed with a ``decisionId``/``optionId`` and NO link at all, while the field
    that exists precisely to say "this reading could not be addressed from its
    option" reported nothing.

    So the assertion is the EDGE, not the reply field: a reply-only check passes on
    exactly the bug.
    """
    option = sdk._create_event("Ship the candidate event", "Observation",
                               startedAt="2026-12-01T10:00:00Z")
    option_id = option.get("eventId") or option["id"]
    other = sdk._create_object("Ship the other candidate", objectKind="WorkItem",
                               status="draft")
    filed = sdk.write_question(["event one", "object one"], [], 0,
                               option_entities=[option_id, other["id"]])
    decision_id = filed["decision_id"]

    rels = dict(_graph(sdk).ro_query(
        "MATCH (e:Event)-[r]->(o) WHERE e.decisionId = $d "
        "AND type(r) STARTS WITH 'about' RETURN o.id, type(r)",
        params={"d": decision_id}).result_set)
    assert rels == {option_id: "aboutEvent", other["id"]: "aboutObject"}, (
        "the Event option is addressed by aboutEvent — the predicate its OWN "
        "label selects, and the one the create door does not wire")
    # …and because the edge is really there, `unlinked` (the honest-gap field) is
    # empty for the right reason rather than by construction.
    assert filed["close_readings"]["unlinked"] == []
    rows = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(rows) == 2, "both options are recorded, not just the addressable one"


def test_a_reading_whose_about_link_never_landed_is_reported_every_time(sdk):
    """The ``about*`` gap is never retired by a retry's silence.

    The same invariant ``provenance_unlinked`` states for ``:Source``, one edge
    over: nothing re-issues the ``about*`` write for an option that already has its
    reading, so a reply that only reported the rows THIS call wrote would report a
    gap exactly once and then retire it — the fast path used to hard-code
    ``unlinked: []``, which is that retirement by construction.

    The gap is made the way the graph can really hold it: the edge is DELETED after
    the write (an Event option, whose link the create door does not wire, is the
    one an ``about*`` mint had to write at all).
    """
    option = sdk._create_event("Ship the candidate event", "Observation",
                               startedAt="2026-12-01T10:00:00Z")
    option_id = option.get("eventId") or option["id"]
    other = sdk._create_object("Ship the other candidate", objectKind="WorkItem",
                               status="draft")
    filed = sdk.write_question(["event one", "object one"], [], 0,
                               option_entities=[option_id, other["id"]])
    decision_id = filed["decision_id"]
    rows = {row["optionId"]: row
            for row in decision_readings.stored_close_readings(sdk, decision_id)}
    kept, lost = rows[option_id], rows[other["id"]]

    # A HALF-written record, plus an `about*` gap on the row that survived.
    _graph(sdk).query("MATCH (e:Event {eventId: $i}) DETACH DELETE e",
                      params={"i": lost["eventId"]})
    _graph(sdk).query(
        "MATCH (e:Event {eventId: $i})-[r:aboutEvent]->() DELETE r",
        params={"i": kept["eventId"]})

    completed = decision_readings.close_readings(sdk, decision_id)
    assert [row["option_id"] for row in completed["written"]] == [lost["optionId"]]
    assert completed["unlinked"] == [option_id], (
        "the row the retry did NOT rewrite still carries its gap")

    # …and the fast path (nothing left to write) reports it too, rather than
    # answering "already recorded" and nothing else.
    again = decision_readings.close_readings(sdk, decision_id)
    assert again["written"] == []
    assert again["reason"] == "already recorded"
    assert again["unlinked"] == [option_id]

    # …and so does the arm that REWRITES every row: the rows already in the graph
    # are still rows whose links can be missing, so a caller must not be able to
    # retire the report by switching arms (that arm's reply would otherwise
    # describe only what it had just written).
    rewriting = decision_readings.close_readings(sdk, decision_id,
                                                if_absent=False)
    assert len(rewriting["written"]) == 2
    assert rewriting["unlinked"] == [option_id]


def test_the_unlinked_gap_is_named_once_even_when_the_row_is_rewritten(sdk):
    """``unlinked`` names OPTION IDS — one entry per option, whichever write left it.

    ⛔ THE SEED AND THE LOOP OVERLAP on the ``if_absent=False`` arm: the seed
    describes the rows already in the graph, and that arm re-writes every option
    including those, so one unaddressable option would be reported twice and read
    as two defects — to the caller the field exists for.

    The gap here is the ``rel is None`` arm (an option whose label the ``about*``
    vocabulary cannot address: the module docstring's honest-gap case, kept because
    the reading's NUMBER must not be dropped for want of a link). ⚠️ Only the
    ``:Source`` NODE is hand-wired — no door in this module mints one — and the
    option becomes an option through the ordinary selection door, which supplies the
    missing ``consideredIn`` edge itself (so the arm is reachable in production:
    ``_file_decision`` refuses a non-epistemic option, ``link_entities('selectedIn')``
    does not).
    """
    url = "https://example.test/paper"
    _graph(sdk).query("MERGE (s:Source {id: $i, url: $u})",
                      params={"i": url, "u": url})
    decision = sdk._create_event("Decision: pick a paper", eventKind="decision",
                                 startedAt="2026-12-01T10:00:00Z", status="live")
    decision_id = decision.get("eventId") or decision["id"]
    # The door supplies the menu edge (it echoes `added_to_menu`) and then writes
    # the close reading — the one row this test then rewrites.
    sdk.link_entities("selectedIn", url, decision_id)
    assert len(decision_readings.stored_close_readings(sdk, decision_id)) == 1

    rewritten = decision_readings.close_readings(sdk, decision_id,
                                                if_absent=False)
    assert len(rewritten["written"]) == 1
    assert rewritten["unlinked"] == [url], (
        "one option, one gap — the seed and the rewrite must not both report it")


def test_a_bare_second_call_does_not_duplicate_the_record(sdk):
    """``if_absent`` defaults to the IDEMPOTENT arm — a bare call is a completion.

    ⛔ The unsafe arm used to be BOTH the default and the undocumented one: with
    ``if_absent=False`` the per-option presence test never ran, so a bare
    ``close_readings(sdk, d)`` appended a whole second record — and nothing at this
    head retires a superseded reading (GAP 2), so the duplicates were permanent.
    A caller who genuinely wants a second record has to say so.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    before = len(decision_readings.stored_close_readings(sdk, decision_id))
    assert before == 2

    again = decision_readings.close_readings(sdk, decision_id)
    assert again["written"] == []
    assert again["reason"] == "already recorded"
    assert len(decision_readings.stored_close_readings(sdk, decision_id)) == before

    # The second-record arm still exists — it is just not what a call omitting the
    # flag gets. Pinned so the default cannot drift back silently.
    duplicated = decision_readings.close_readings(sdk, decision_id,
                                                 if_absent=False)
    assert len(duplicated["written"]) == before
    assert (len(decision_readings.stored_close_readings(sdk, decision_id))
            == before * 2)


def test_the_reading_and_its_link_survive_a_rebuild(sdk, tmp_path):
    """The readings REPLAY with their numbers, their basis and their ``about*`` edges.

    ⚠️ The ``:Source`` link does NOT (a ``references`` whose source endpoint is a
    ``:Source`` is the shape the record carrier declines — ``#9834`` owns the fold
    change), which is why ``decisionId`` is a durable PROPERTY on the reading: the
    provenance stays answerable from the record after the edge is gone.
    ⛔ The absence is NOT asserted — pinning a known gap's output is how a
    legitimate fix to it becomes a red test.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    before = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(before) == 2

    sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)

    after = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(after) == 2
    assert [row["value"] for row in after] == [row["value"] for row in before]
    assert ({row["readingBasisNode"] for row in after}
            == {row["readingBasisNode"] for row in before})
    about = _graph(sdk).ro_query(
        "MATCH (e:Event)-[r]->(o) WHERE e.decisionId = $d "
        "AND type(r) STARTS WITH 'about' RETURN count(r)",
        params={"d": decision_id}).result_set
    assert about[0][0] == 2, "the link to the measured option replays"


def test_close_refuses_a_decision_that_has_not_ended(sdk):
    """An open decision has numbers, but no CLOSE record — it is a read."""
    open_decision = sdk._create_event("Decision: still deliberating",
                                      eventKind="decision", status="live")
    decision_id = open_decision.get("eventId") or open_decision["id"]
    with pytest.raises(ValueError, match="has not ended"):
        decision_readings.close_readings(sdk, decision_id)
