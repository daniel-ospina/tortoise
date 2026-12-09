"""#15147 S10 — the numbers a decision saw, written when it concludes.

The design of record is
``docs/plans/2026-12-03-decision-process-and-options.md`` §6. Its requirement is
narrow and easy to satisfy in the wrong way, so each test asserts a GRAPH fact
rather than a reply field:

  * **one reading per option, in the goal-measurement shape** — value + unit +
    as-of + ``:Source`` + basis, appended (never edited), readable through the
    doors that already exist;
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

#: The per-node markers the scenario arm can report. The middle one is the
#: load-bearing one: ``scenario-committed`` means the number reported is the
#: graph's COMMITTED belief (nothing in the calculation reached the node), which
#: is exactly the fact a reader cannot recover from the value alone.
BASIS_NODE_MARKERS = ("scenario", "scenario-committed", "not-computed")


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

    ranking = {row["option_id"]: row for row in sdk._rank_options(decision_id)["options"]}
    for row in rows:
        option_id = row["optionId"]
        assert row["eventKind"] == decision_readings.READING_EVENT_KIND
        assert row["readingKind"] == decision_readings.CLOSE_READING_KIND
        assert row["decisionId"] == decision_id
        # The number is the ranking's number, not a second calculation — to
        # within float noise: a LATER `_rank_options` over the graph this close
        # just added to re-runs the iteration and settles a few ULPs apart. That
        # is precisely why the reading is pinned instead of re-derived: the close
        # record is the number AS OF the close, and a fresh one is a different
        # calculation (design §6's staleness argument, one direction over).
        assert row["value"] == pytest.approx(
            ranking[option_id]["confidence"], abs=1e-9)
        assert row["unit"] == decision_readings.CONFIDENCE_UNIT
        assert row["startedAt"] == ended_at
        # ⛔ THE BASIS, per reading: which state the calculation stood on.
        assert row["readingBasis"] == "scenario"
        assert row["readingBasisNode"] in BASIS_NODE_MARKERS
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


def test_the_reading_carries_its_source_and_is_readable_from_the_option(sdk):
    """``:Source`` + the goal-measurement reader, both through existing doors.

    The reading is deliberately the SAME shape ``goal_judgement.latest_readings``
    already reads (``(e:Event)-[:aboutObject]->(o)`` with value/unit/startedAt),
    so an option that is an Object is readable by that reader with no change to
    it — and the ``:Source`` the machine-reading rule (D10) requires is attached
    by the second write the shape needs.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]

    sources = _graph(sdk).ro_query(
        "MATCH (s:Source)-[:references]->(e:Event) "
        "WHERE e.decisionId = $d RETURN s.url", params={"d": decision_id},
    ).result_set
    assert {url for (url,) in sources} == {f"decision:{decision_id}"}
    assert len(sources) == 2, "one source link per reading"

    shown = latest_readings(sdk, filed["outcome"])
    assert len(shown) == 1
    assert shown[0].available
    assert shown[0].unit == decision_readings.CONFIDENCE_UNIT
    assert shown[0].started_at == _event(sdk, decision_id)["endedAt"]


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
    assert latest_readings(sdk, option["id"]) == []


def test_the_close_record_is_written_once_per_decision(sdk):
    """A re-issued selection must not append a second close record.

    ⛔ Idempotence here is an EXISTENCE test, not a retirement one: nothing at
    this head retires a superseded reading (measurement plan §3 row 2 is ⛔), so
    the automatic hook guards instead of appending twice.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    before = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(before) == 2

    # Re-assert the very same selection — the door's repair path for a failed
    # close write, and an ordinary idempotent link.
    sdk.link_entities("selectedIn", filed["outcome"], decision_id)
    after = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(after) == len(before), "the close record is not appended twice"
    assert {row["eventId"] for row in after} == {row["eventId"] for row in before}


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


def test_the_reading_shape_survives_a_rebuild(sdk, tmp_path):
    """The readings and their ``about*`` edges REPLAY; the ``:Source`` link does not.

    ⛔ Both halves are asserted, because only one of them is good news. A
    ``references`` whose source endpoint is a ``:Source`` is the shape the record
    carrier DECLINES (``SOURCE_ENDPOINT_CANONICAL_RELS``), so a rebuild keeps the
    number, its basis and its link to the option, and loses the ``:Source``
    EDGE — which is why ``decisionId`` is a durable PROPERTY on the reading: the
    provenance stays answerable from the record after the edge is gone.
    """
    filed = sdk.write_question(["JSON", "YAML"], ["JSON is everywhere"], 0)
    decision_id = filed["decision_id"]
    before = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(before) == 2

    sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)

    after = decision_readings.stored_close_readings(sdk, decision_id)
    assert len(after) == 2
    assert [row["value"] for row in after] == [row["value"] for row in before]
    assert all(row["readingBasisNode"] in BASIS_NODE_MARKERS for row in after)
    about = _graph(sdk).ro_query(
        "MATCH (e:Event)-[r]->(o) WHERE e.decisionId = $d "
        "AND type(r) STARTS WITH 'about' RETURN count(r)",
        params={"d": decision_id}).result_set
    assert about[0][0] == 2, "the link to the measured option replays"
    assert _graph(sdk).ro_query(
        "MATCH (s:Source)-[:references]->(e:Event) WHERE e.decisionId = $d "
        "RETURN count(s)", params={"d": decision_id}).result_set[0][0] == 0, (
            "the :Source link is live-only — stated in the module docstring, "
            "pinned here so the residual cannot quietly become a claim")


def test_close_refuses_a_decision_that_has_not_ended(sdk):
    """An open decision has numbers, but no CLOSE record — it is a read."""
    open_decision = sdk._create_event("Decision: still deliberating",
                                      eventKind="decision", status="live")
    decision_id = open_decision.get("eventId") or open_decision["id"]
    with pytest.raises(ValueError, match="has not ended"):
        decision_readings.close_readings(sdk, decision_id)
