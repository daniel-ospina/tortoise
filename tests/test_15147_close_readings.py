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


def _drop_about_edges(sdk, predicate: str, params: dict) -> None:
    """Delete the ``about*`` edge(s) matching ``predicate`` — the #3586 gap.

    ⛔ ONE raw write for BOTH callers: the untyped-receiver ratchet in
    ``tools/sdk_privatise.py --check`` counts every ``.query(`` site and REFUSES
    an increase, so the deletion this file needs twice shares one here rather
    than adding a second (the same reason the sibling relationships file
    consolidates its two ``_set_point_props`` writers). ``predicate`` is
    test-authored Cypher over the already-bound ``e`` — never caller data — and
    every VALUE is still a parameter.

    ⛔ NOT the private ``_query`` alias. It is the SAME guarded path, so routing a
    NEW raw write through it leaves the ratchet reporting "equal to the baseline,
    so nothing was added" while a raw write WAS added — the residue metric would
    answer CLEAN about a file that grew. CONSOLIDATE a site; never rename one to
    hide it from the count.
    """
    _graph(sdk).query(
        "MATCH (e:Event)-[r]->() WHERE type(r) STARTS WITH 'about' "
        f"AND {predicate} DELETE r",
        params=params,
        confirm_destructive=True)


def _about_edges_to_option(sdk, option_id: str) -> int:
    """How many ``about*`` edges point AT ``option_id`` — the fixture's GROUND TRUTH.

    ⛔ THE TARGET IS CONSTRAINED, not just the source. An edge leaving the reading
    for SOME OTHER point is not a link to this option, and measuring only
    ``e.optionId = $o`` would call that "pointing at the option" — the #3586
    endpoint-resolution defect this whole file is about, re-created in its own
    oracle. ``_about_linked`` asks the same target question
    (``tortoise/decision_readings.py``), so the two agree on what a link IS.

    ⛔ NOT ``_about_linked``. That probe is what this file JUDGES, so asking it to
    certify its own fixture makes a probe defect read as a fixture defect: an
    always-False probe reds a caller-grain precondition with a message pointing
    at a fixture that is intact (measured). The graph answers the fixture
    question at both ends; the only question put to the probe is the caller-grain
    one this test exists to ask.
    """
    return _graph(sdk).ro_query(
        "MATCH (e:Event)-[r]->(o) WHERE type(r) STARTS WITH 'about' "
        "AND e.optionId = $o AND (o.id = $o OR o.eventId = $o) "
        "RETURN count(r)",
        params={"o": option_id}).result_set[0][0]


def test_a_concluded_decision_records_one_reading_per_option(sdk):
    """The close record IS the ranking: value, unit, as-of, source, basis.

    ⛔ THE AS-OF IS THE DECISION'S OWN ``endedAt``, not the write clock: a reading
    taken "at close" is dated by the close, and two clocks would let a re-run
    look like a later measurement of a changed graph.
    """
    filed = sdk._write_question(["JSON", "YAML", "TOML"],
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
    filed = sdk._write_question(["supported", "untouched"],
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
    filed = sdk._write_question(["confident", "unbacked"], [], 0,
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
    filed = sdk._write_question(["retired", "standing"], [], 0,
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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    rows = decision_readings.stored_close_readings(sdk, decision_id)
    kept, lost = rows[0], rows[1]

    # A HALF-written record, plus a provenance gap on the row that survived.
    _graph(sdk).query("MATCH (e:Event {eventId: $i}) DETACH DELETE e",
                      params={"i": lost["eventId"]})

    def unlink_source():
        _graph(sdk).query(
            "MATCH (s:Source)-[r:references]->(e:Event {eventId: $i}) DELETE r",
            params={"i": kept["eventId"]})

    unlink_source()

    completed = decision_readings.close_readings(sdk, decision_id,
                                                 if_absent=True)
    assert [row["option_id"] for row in completed["written"]] == [lost["optionId"]]
    assert completed["provenance_unlinked"] == [kept["eventId"]], (
        "the row the retry did NOT rewrite still carries its gap")

    # …and the fast path (nothing left to write) reports it too.
    unlink_source()
    again = decision_readings.close_readings(sdk, decision_id, if_absent=True)
    assert again["written"] == []
    assert again["reason"] == "already recorded"
    assert again["provenance_unlinked"] == [kept["eventId"]]


def test_a_sibling_events_about_edge_does_not_answer_for_the_reading(sdk):
    """⛔ ANOTHER event's ``about*`` edge must not answer for the RECORDED reading.

    ``_about_linked`` asks whether the recorded reading carries *its* link, and a
    reply that read a sibling's edge as the reading's own would retire the gap
    report the probe exists to produce (#15725). The graph is made the way it can
    really hold the gap: this test REMOVES the recorded reading's ``about*`` edge,
    leaving the state a no-oped write leaves (the ``#3586`` silent-miss arm),
    while a DIFFERENT event carries an ``about*`` edge to the SAME option.

    ⛔ A CONTRACT ASSERTION, NOT THIS SHAPE'S FAIL-BEFORE — stated rather than
    implying a guard the lane does not hold:

      * the RAW statement is engine-sensitive. On FalkorDB 6.0.1 (graph module
        60001) an unbarred re-binding DROPS the ``e.id`` predicate, so the count
        grows by one per sibling event carrying an ``about*`` edge to the same
        option. Because the ``DELETE`` above strips the reading's OWN edge, this
        fixture reproduces the minimal repro's numbers exactly: ``1`` for the
        unlinked reading, ``21`` with twenty more sibling events, ``0`` barriered.
      * the DISPATCHED probe is not engine-sensitive at all. ``_about_linked``
        asks through ``sdk._get_proj().g.ro_query``, and ``_GuardedGraph``
        applies ``cypher_guard._predicate_drop_barrier`` on engines >= 6.0.0 —
        so deleting the ``WITH e`` source line cannot change this test's answer
        on ANY engine: on >= 6.0.0 the guard re-adds the barrier, and on the
        4.20.x lane engines ``_predicate_barrier_required`` is ``False`` and no
        barrier is re-added — the test still passes there because THAT engine
        binds the shape (the first bullet), not because the guard acted.
        Measured both
        ways, and at both layers: on the lane engine the test still passes with
        the barrier deleted, and on a throwaway 6.0.1 container (module 60001)
        the unbarriered statement returns ``count=0`` for the unlinked reading
        when it is DISPATCHED through ``_GuardedGraph``, while the same
        statement sent RAW returns ``count=1``. The same holds for the docker
        pin (``tools/test_lane.py``'s ``LANE_IMAGE_PIN``, 4.20.6).
        ⚠️ This fixture itself is EMBEDDED and cannot be moved: ``sdk`` passes an
        explicit ``db_path``, and an explicit path wins over ``TORTOISE_DB_URI``
        (``tortoise/sdk.py``). Pointing a lane at 6.0.1 changes nothing here
        (measured: that container's ``GRAPH.LIST`` stays empty), so the figures
        above are the STATEMENT's, measured outside this test.
      * the real fail-before for the WRITTEN shape is therefore the STATIC rail,
        ``tests/test_relationships_bounded.py::
        test_no_query_loses_its_id_predicate``, which inventories source Cypher
        that the guard cannot rewrite.

    So this test pins the probe's contract at the grain a caller sees — the
    ``unlinked`` list ``close_readings`` returns — not the private helpers behind
    it, and not a runtime failure no engine here produces. It has teeth in BOTH
    directions (measured): stubbing ``_about_linked`` to always-True (a sibling's
    edge answering for the reading) or to always-False (the other option's real
    link reported as a gap) each reddens it.
    """
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    option_id = filed["option_ids"][0]

    # ⛔ NOT `decision_readings.close_readings(sdk, decision_id)` after
    # `write_question` — the decision is ALREADY closed by it (its own payload
    # reports `written: 2`), so that call returns `reason="already recorded"`
    # with an EMPTY `written` list: it seeds nothing while reading as fixture
    # setup (measured).
    # The fixture is then proven at BOTH ends, so the last assertion can only
    # name the sibling defect if the gap was really there and is really gone.
    assert _about_edges_to_option(sdk, option_id) >= 1, (
        "fixture precondition: the recorded reading must carry an about* edge "
        "pointing at this option before the delete — otherwise the fixture never "
        "held the link the delete is supposed to remove, and every assertion "
        "below PASSES having exercised nothing (measured: with the edge absent "
        "and the delete a no-op, this test goes green)")

    # Make the gap the way the graph really holds it: the RECORDED reading's
    # `about*` edge never landed, while a separate, non-reading event carries one
    # to the same option. A non-reading sibling is deliberate —
    # `_recorded_readings` overwrites per option with no ORDER BY, so a second
    # *reading* of the same option would make this assertion order-dependent.
    _drop_about_edges(sdk, "e.optionId = $o", {"o": option_id})
    assert _about_edges_to_option(sdk, option_id) == 0, (
        f"the delete left {_about_edges_to_option(sdk, option_id)} about* "
        "edge(s) to the option — the last assertion would then blame the "
        "sibling for a fixture that never held the gap")

    sibling = sdk._create_event("a sibling note, not this decision's reading",
                                "Observation")
    sibling_id = sibling.get("eventId") or sibling["id"]
    assert sdk._get_proj().create_about_edge(
        sibling_id, option_id, "aboutObject", target_label="Object")

    gap = decision_readings.close_readings(sdk, decision_id)
    assert gap["unlinked"] == [option_id], (
        f"close_readings reported {gap['unlinked']!r} for a record whose ONLY gap "
        f"is {option_id!r}. Both directions land here and neither is the same "
        "defect: too PERMISSIVE (the probe read the SIBLING's about* edge as "
        "this reading's own — the id predicate did not bind) leaves the gap "
        "out, while too STRICT (a reading that IS linked reported unlinked) "
        "adds the other option (#15725)")


def test_the_deliberation_window_never_inverts(sdk):
    """``startedAt <= endedAt`` — the end is stamped by the selection, not before it.

    ⛔ The two ends are written by two different places (the create, and the
    ``selectedIn`` door), so they must agree on ONE spelling: with microseconds on
    one and whole seconds on the other, the end lands *before* the start on every
    call and the record says the deliberation concluded before it opened.
    """
    from datetime import datetime

    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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
    filed = sdk._write_question(["small", "big"], [], 0,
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
    filed = sdk._write_question(["event one", "object one"], [], 0,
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
    filed = sdk._write_question(["event one", "object one"], [], 0,
                               option_entities=[option_id, other["id"]])
    decision_id = filed["decision_id"]
    rows = {row["optionId"]: row
            for row in decision_readings.stored_close_readings(sdk, decision_id)}
    kept, lost = rows[option_id], rows[other["id"]]

    # A HALF-written record, plus an `about*` gap on the row that survived.
    _graph(sdk).query("MATCH (e:Event {eventId: $i}) DETACH DELETE e",
                      params={"i": lost["eventId"]})
    _drop_about_edges(sdk, "e.eventId = $i", {"i": kept["eventId"]})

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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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
    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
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


def test_a_close_reading_carries_its_source_edge_without_a_second_write(sdk):
    """#16700 — the reading's ``:Source`` edge is the RECORD's, not a second write.

    The reading's ``EventRecorded`` payload carries ``sourceUrl``, and the fold
    materializes ``(Source)-[:references]->(Event)`` from it (#16631). The extra
    ``link_entities("references", …)`` per reading re-wrote the same node and edge
    at 12 graph statements apiece inside the one door a decision conclusion waits
    on, so it is gone; the gap report is still earned by ONE verification lookup.
    """
    filed = sdk._write_question(["JSON", "YAML", "TOML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    source_url = f"{decision_readings.SOURCE_URL_PREFIX}{decision_id}"

    linked = _graph(sdk).ro_query(
        "MATCH (s:Source {url: $u})-[:references]->(e:Event) "
        "WHERE e.eventKind = $k RETURN count(e)",
        params={"u": source_url,
                "k": decision_readings.READING_EVENT_KIND}).result_set
    assert linked[0][0] == 3, "every close reading carries its :Source edge"

    # One verification lookup answers for the whole close, and it reports no gap.
    seen: list[int] = []
    real_many = decision_readings._provenance_linked_many

    def spy_many(sdk_, ids, url):
        seen.append(len(ids))
        return real_many(sdk_, ids, url)

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(decision_readings, "_provenance_linked_many", spy_many)
        again = decision_readings.close_readings(sdk, decision_id, if_absent=True)
    assert again["provenance_unlinked"] == []
    assert again["reason"] == "already recorded"
    assert seen == [3], "one lookup answers for the three recorded readings"


def test_close_reading_sub_writes_skip_the_connection_advisory(sdk):
    """#16700 — the fan-out's sub-writes pay no 400-row connection advisory scan.

    The readings are internal sub-writes of the ``selectedIn`` door (it surfaces
    counts and ids, never a per-write advisory), so they run inside the SDK's
    composite-write scope (#16804) — the public door's own write keeps its scan.
    """
    from tortoise import sdk as sdk_mod

    filed = sdk._write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    reads: list[dict] = []
    real_report = sdk._connection_report

    def spy_report(*a, **kw):
        report = real_report(*a, **kw)
        reads.append(report["stored"]["checked"])
        return report

    sdk._connection_report = spy_report
    try:
        decision_readings.close_readings(sdk, decision_id, if_absent=False)
        assert reads, "the sub-writes still build their advisory envelope"
        assert all(
            r["rows_scanned"] == 0 and "composite write" in str(r.get("reason"))
            for r in reads), "the internal sub-writes must skip the 400-row scan"
        reads.clear()
        sdk.create_entity("point", "a public door write keeps its advisory scan",
                          pointKind="statement")
        assert any(r["rows_scanned"] > 0 for r in reads), (
            "the scope must not leak onto a caller's own write")
    finally:
        sdk._connection_report = real_report
    assert sdk_mod._composite_write_active() is False


def test_support_drift_matches_only_affected_claim_ids(sdk):
    from tortoise.support_drift import _decisions

    graph = _graph(sdk)
    graph.query(
        "CREATE (d:Event {eventId:'decision', eventKind:'decision', status:'live', endedAt:'closed'}), "
        "(o:Object {id:'option'})-[:consideredIn]->(d), "
        "(:Subject {id:'direct'})-[:NAND]->(o), "
        "(op:Point {is_operator:true})-[:IMPL]->(o), "
        "(op)-[:IMPL]->(:Event {id:'input'}), "
        "(:Object {id:'standalone-option'})-[:consideredIn]->(d), "
        "(:Point {name:'unrelated'})-[:consideredIn]->(d)"
    )
    for claim_id in ("standalone-option", "option", "direct", "input"):
        assert _decisions(graph, {claim_id}) == {"decision": "closed"}
    assert _decisions(graph, {"unrelated"}) == {}


def test_support_moves_preserve_selection_and_reuse_close_readings(sdk, tmp_path):
    from tortoise import event_store
    from tortoise.agent_permissions import agent_visibility
    from tortoise.ep_visibility import VisibilityFrame, ep_visibility_scope

    def movements():
        return sdk.poll_events(types=["CommitmentSupportMoved"])["events"]

    a, b = [sdk._create_point("statement", text)["id"]
            for text in ("Original supplier is best", "Other supplier is best")]
    sdk._set_point_baseline(a, 1.2, 1, source="set-by-author")
    decision = sdk._write_question(
        ["original", "other"], [], 0, option_entities=[a, b])["decision_id"]
    readings = _close(sdk, decision)
    assert len(readings) == 2
    assert movements() == []
    cursor = sdk.poll_events()["next_cursor"]

    evidence = sdk._create_point("statement", "Audit confirms other supplier qualifies")["id"]
    sdk._set_point_baseline(evidence, 90, 1, source="set-by-author")
    sdk._create_operator("IMPL", evidence, [b])
    with ep_visibility_scope(agent_visibility(None, "g", "read", capabilities=["read", "write"])):
        sdk._dream(mode="local", require_calibration=False)
        first, = movements()
    payload = first["payload"]
    assert payload["id"] == decision
    assert payload["leader_before"] == a and payload["leader_now"] == b
    assert payload["leader_flipped"] and payload["selected"] == [a]
    assert payload["before"][b] == readings[b]["value"]
    assert payload["now"][b] > payload["now"][a]
    assert payload["evidence_ids"] == [evidence]
    assert set(payload["reading_ids"]) == {r["eventId"] for r in readings.values()}
    assert "CommitmentSupport" not in (tmp_path / "journal.jsonl").read_text()

    with ep_visibility_scope(VisibilityFrame(
        visible_ids=frozenset({decision, a, b, evidence}),
        all_spaces=False, allowed_space_ids=frozenset({"x"}),
    )):
        assert movements() == []
    with ep_visibility_scope(VisibilityFrame(all_spaces=True, allow_raw_sources=False)):
        assert movements() == []
    with ep_visibility_scope({decision, a, b}):
        assert movements() == []
        assert sdk.poll_events(after=cursor, types=[first["type"]])["next_cursor"] == cursor
        assert all(row["type"] != first["type"] for row in sdk.poll_events()["events"])

    for _ in range(3):
        sdk._dream(mode="full", require_calibration=False)
    assert movements() == [first]
    for alpha, beta in [(1, 90), (90, 1)]:
        sdk._set_point_baseline(evidence, alpha, beta, source="set-by-author")
        sdk._dream(mode="full", require_calibration=False)
    rows = movements()
    assert [r["payload"]["leader_now"] for r in rows] == [b, a, b]
    assert len({r["event_id"] for r in rows}) == 3
    assert rows[2]["payload"]["previous_event_id"] == rows[1]["event_id"]
    assert sdk._rank_options(decision)["selected"] == [a]
    assert _close(sdk, decision) == readings

    # Losing the retained parent must not make a different comparison
    # indistinguishable from the original to a consumer deduping by event ID.
    event_store.purge_overflow(sdk._get_proj(), max_events=0)
    sdk._set_point_baseline(evidence, 5, 1, source="set-by-author")
    sdk._dream(mode="full", require_calibration=False)
    after_purge, = movements()
    assert after_purge["payload"]["previous_event_id"] is None
    assert after_purge["payload"]["now"] != first["payload"]["now"]
    assert after_purge["event_id"] != first["event_id"]


def test_support_requires_comparable_scores_and_an_unrestricted_pass(sdk, monkeypatch):
    from tortoise import support_drift
    from tortoise.ep_visibility import ep_visibility_scope

    a, b = [sdk._create_point("statement", text)["id"]
            for text in ("Ship this week", "Ship next week")]
    sdk._set_point_baseline(a, 20, 1)
    d = sdk._write_question(["now", "later"], [], 0, option_entities=[a, b])["decision_id"]
    evidence = sdk._create_point("statement", "Carrier has a slot next week")["id"]
    sdk._set_point_baseline(evidence, 90, 1)
    sdk._create_operator("IMPL", evidence, [b])

    def refresh(**kwargs):
        sdk._dream(mode="full", require_calibration=False, **kwargs)

    refresh(stamp_dreamed_at=False)
    with ep_visibility_scope({a, b, d, evidence}):
        refresh()
    readings = list(_close(sdk, d).values())
    with monkeypatch.context() as patch:
        patch.setattr(support_drift, "stored_close_readings", lambda *_: readings[:1])
        refresh()
    assert sdk.poll_events(types=["CommitmentSupportMoved"])["events"] == []

    refresh()
    event, = sdk.poll_events(types=["CommitmentSupportMoved"])["events"]
    payload = event["payload"]
    assert payload["leader_before"] == payload["leader_now"] == a
    assert not payload["leader_flipped"] and payload["delta"][b] > 0


def test_support_retries_when_another_movement_commits_first(sdk, monkeypatch):
    from tortoise import event_store

    a, b = [sdk._create_point("statement", text)["id"]
            for text in ("Original", "Challenger")]
    sdk._set_point_baseline(a, 1.2, 1, source="set-by-author")
    decision = sdk._write_question(
        ["original", "challenger"], [], 0, option_entities=[a, b])["decision_id"]
    _close(sdk, decision)
    evidence = sdk._create_point("statement", "Audit supports challenger")["id"]
    sdk._set_point_baseline(evidence, 90, 1, source="set-by-author")
    sdk._create_operator("IMPL", evidence, [b])

    append = event_store.append_event
    inserted = False

    def interleave(proj, seq, type_, payload, event_id, **kwargs):
        nonlocal inserted
        if type_ == "CommitmentSupportMoved" and not inserted:
            inserted = True
            earlier = {**payload, "now": {a: 0.4, b: 0.6}}
            append(proj, seq, type_, earlier, event_id, **kwargs)
            seq = event_store.next_seq(proj)
        return append(proj, seq, type_, payload, event_id, **kwargs)

    monkeypatch.setattr(event_store, "append_event", interleave)
    sdk._dream(mode="local", require_calibration=False)
    first, second = sdk.poll_events(types=["CommitmentSupportMoved"])["events"]
    assert second["payload"]["previous_event_id"] == first["event_id"]
    assert second["payload"]["before"] == first["payload"]["now"]
    assert second["payload"]["now"][b] > first["payload"]["now"][b]


def test_hidden_support_movement_does_not_expire_scoped_cursor(sdk, monkeypatch):
    from tortoise import event_store
    from tortoise.ep_visibility import ep_visibility_scope

    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "graph")
    monkeypatch.setattr(sdk, "_maybe_purge_events", lambda proj: None)
    proj = sdk._get_proj()
    decision = sdk._create_point("statement", "Visible event subject")["id"]
    payload = {"id": decision}
    for type_ in ("PointAdded", "PointAdded"):
        seq = event_store.next_seq(proj)
        event_store.append_event(proj, seq, type_, payload, f"ordinary-{seq}")
    cursor = sdk._encode_cursor(seq - 1)
    with ep_visibility_scope({decision}):
        before = sdk.poll_events(after=cursor)
        assert [row["seq"] for row in before["events"]] == [seq]
    event_store.append_event(
        proj, event_store.next_seq(proj), "CommitmentSupportMoved", payload, "passive",
        ts="2000-01-01T00:00:00+00:00")
    assert event_store.purge_expired(proj) == 1
    with ep_visibility_scope({decision}):
        assert sdk.poll_events(after=cursor) == before
    event_store.append_event(
        proj, event_store.next_seq(proj), "CommitmentSupportMoved", payload, "passive-2")
    event_store.purge_overflow(proj, max_events=2)
    with ep_visibility_scope({decision}):
        assert sdk.poll_events(after=cursor) == before
        event_store.purge_overflow(proj, max_events=0)
        with pytest.raises(ValueError, match="cursor expired"):
            sdk.poll_events(after=cursor)


def test_passive_append_loss_does_not_degrade_scoped_poll(sdk, monkeypatch):
    from tortoise import event_store
    from tortoise.ep_visibility import ep_visibility_scope
    from tortoise.shared_state.events import SUPPORT_MOVED

    monkeypatch.setenv("TORTOISE_RECORD_GRAPH_EVENT_MODE", "graph")
    subject = sdk._create_point("statement", "Visible event subject")["id"]
    proj = sdk._get_proj()
    query = type(proj.g).query

    def refuse_passive(graph, statement, *args, **kwargs):
        if statement.endswith("RETURN e.event_id") and kwargs.get("params", {}).get("type") == SUPPORT_MOVED:
            raise RuntimeError("passive insert refused")
        return query(graph, statement, *args, **kwargs)

    monkeypatch.setattr(type(proj.g), "query", refuse_passive)
    try:
        assert not event_store.append_event(
            proj, event_store.next_seq(proj), SUPPORT_MOVED, {"id": subject}, "lost-passive")
        with ep_visibility_scope({subject}):
            assert any(row["payload"].get("id") == subject for row in sdk.poll_events()["events"])
        with pytest.raises(event_store.ChangeFeedDegraded, match=SUPPORT_MOVED):
            sdk.poll_events()

        event_store.record_degraded(
            proj, "append", "PointAdded", "lost-ordinary", RuntimeError("ordinary insert refused"))
        event_store.record_degraded(
            proj, "append", SUPPORT_MOVED, "lost-passive-again", RuntimeError("passive insert refused"))
        with ep_visibility_scope({subject}):
            with pytest.raises(event_store.ChangeFeedDegraded, match="PointAdded") as error:
                sdk.poll_events()
            assert SUPPORT_MOVED not in str(error.value)
            assert "passive insert refused" not in str(error.value)
    finally:
        event_store.clear_degraded(proj.graph_name)


@pytest.mark.parametrize("newer", ["new_epoch", "same_epoch", "restricted", "targeted"])
def test_support_rejects_older_append_after_newer_no_movement(sdk, monkeypatch, newer):
    from types import SimpleNamespace

    from tortoise import event_store, support_drift
    from tortoise.ep_visibility import ep_visibility_scope
    from tortoise.shared_state.events import SUPPORT_MOVED

    a, b = [sdk._create_point("statement", text)["id"]
            for text in ("Original", "Challenger")]
    sdk._set_point_baseline(a, 1.2, 1, source="set-by-author")
    decision = sdk._write_question(
        ["original", "challenger"], [], 0, option_entities=[a, b])["decision_id"]
    close_scores = {option: row["value"] for option, row in _close(sdk, decision).items()}
    evidence = sdk._create_point("statement", "Audit supports challenger")["id"]
    sdk._set_point_baseline(evidence, 90, 1, source="set-by-author")
    sdk._create_operator("IMPL", evidence, [b])

    append = event_store.append_event
    rank = sdk._rank_options
    interleaved = False

    def finish_newer_refresh(proj, seq, type_, payload, event_id, **kwargs):
        nonlocal interleaved
        if type_ == SUPPORT_MOVED and not interleaved:
            interleaved = True
            newer_epoch = sdk._advance_ep_version() if newer == "new_epoch" else sdk._ep_epoch()

            def rank_at_close(decision_id):
                result = rank(decision_id)
                result["options"] = [
                    {**row, "confidence": close_scores[row["option_id"]]}
                    for row in result["options"]
                ]
                result["basis"] = {**result["basis"], "ep_version": newer_epoch}
                return result

            # An ordinary refresh can move clamped posteriors without a new
            # epoch. Any retry of the delayed write must see the newer scores.
            monkeypatch.setattr(sdk, "_rank_options", rank_at_close)
            if newer == "targeted":
                result = sdk._compute_confidence(anchors=[b], require_calibration=False)
                assert b in result["confidences"]
            else:
                scope = {a, b, decision, evidence} if newer == "restricted" else None
                with ep_visibility_scope(scope):
                    support_drift.record_movements(
                        sdk, SimpleNamespace(_last_belief_write_count=1, _last_run_ep_version=newer_epoch),
                        {"affected_claims": [b]},
                    )
            assert sdk._ep_epoch() == newer_epoch
            assert sdk.poll_events(types=[SUPPORT_MOVED])["events"] == []
        return append(proj, seq, type_, payload, event_id, **kwargs)

    monkeypatch.setattr(event_store, "append_event", finish_newer_refresh)
    sdk._dream(mode="local", require_calibration=False)
    assert interleaved
    assert sdk.poll_events(types=[SUPPORT_MOVED])["events"] == []
