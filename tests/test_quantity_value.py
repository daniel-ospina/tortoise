"""#15910 / #16297 R1 — the ``quantity`` value shape and reading immutability.

Outcome coverage only: the shape validates and stores; an ordinary editable
entity's quantity change becomes 19 and survives journal replay; an imported
reading Event's value is immutable in place (15 survives, before and after
replay) and a correction is a NEW reading Event plus a separate status
retirement; the direct Event API refuses the same in-place edits before any
durable effect.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.api import EventAPI
from tortoise.goal_judgement import latest_readings
from tortoise.live import ReadingValueImmutableError
from tortoise.log import EventLog
from tortoise.money import money_props
from tortoise.percent import PercentValueError
from tortoise.projection import _replay_write_scope
from tortoise.quantity import (
    QuantityValueError,
    quantity_props,
    read_quantity_value,
)
from tortoise.sdk import TortoiseSDK


@pytest.fixture
def q_env(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    journal = events / "events.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "quantity.db"),
                      event_log_path=str(journal))
    yield sdk, events, journal
    sdk.close()


def _journal(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


def _node(sdk, label, key, value):
    rows = sdk._get_proj().g.ro_query(
        f"MATCH (n:{label} {{{key}:$v}}) RETURN properties(n)",
        params={"v": value},
    ).result_set
    assert rows, f"no :{label} with {key}={value!r}"
    return rows[0][0]


def _components(sdk, label, key, value):
    node = _node(sdk, label, key, value)
    return (node.get("quantityMinor"), node.get("quantityExponent"),
            node.get("unit"))


def _reading(sdk, indicator_id, minor, *, at, name="reading"):
    return sdk._create_event(
        f"{name} {at}", "measurement",
        aboutObject=indicator_id, startedAt=at,
        **quantity_props(minor, unit="orgs"),
    )


def test_quantity_shape_and_write_gate(q_env):
    sdk, _events, journal = q_env
    props = quantity_props(42, unit="orgs")
    assert props == {"quantityMinor": 42, "quantityExponent": 0,
                     "unit": "orgs"}
    assert read_quantity_value(props) == (42, 0, "orgs")
    assert "verbatim" not in props

    # A legacy bare unit is metadata, not a malformed quantity.
    assert read_quantity_value({"unit": "USD"}) is None
    legacy = sdk._create_event("Legacy reading", "measurement",
                               value=5, unit="minutes")
    assert legacy["id"]

    with pytest.raises(QuantityValueError):
        quantity_props(True, unit="orgs")
    with pytest.raises(QuantityValueError):
        quantity_props(42.5, unit="orgs")
    with pytest.raises(QuantityValueError):
        quantity_props(42, unit="orgs", quantity_exponent=-1)
    with pytest.raises(QuantityValueError):
        quantity_props(42, unit="orgs", quantity_exponent=10)
    with pytest.raises(QuantityValueError):
        quantity_props(42, unit="")

    indicator = sdk._create_object("Paying orgs", "indicator")
    with pytest.raises(QuantityValueError):
        sdk._create_object("Broken", "indicator", quantityMinor=10)
    obj = sdk._create_object("Tranche orgs", "indicator",
                             **quantity_props(42, unit="orgs"))
    point = sdk._create_point("statement", "Paying orgs point",
                              **quantity_props(42, unit="orgs"))
    before = len(_journal(journal))
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(obj["id"], unit=None)
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(point["id"], unit=None)
    with pytest.raises(QuantityValueError):
        sdk._update_point(point["id"], unit=None)
    assert _components(sdk, "Object", "id", obj["id"]) == (42, 0, "orgs")
    assert _components(sdk, "Point", "id", point["id"]) == (42, 0, "orgs")
    assert len(_journal(journal)) == before, (
        "a refused malformed quantity must leave the journal unchanged")

    with pytest.raises((PercentValueError, QuantityValueError)):
        sdk._create_event(
            "Clashing verbatim", "measurement",
            aboutObject=indicator["id"],
            **money_props(1900, "USD", minor_unit_exponent=2,
                          verbatim="$19"),
            **quantity_props(1, unit="orgs"),
        )


def test_ordinary_quantity_edit_survives_replay(q_env):
    sdk, events, journal = q_env
    obj = sdk._create_object("Tranche", "indicator",
                             **quantity_props(15, unit="orgs"))
    point = sdk._create_point("statement", "Paying orgs claim",
                              **quantity_props(15, unit="orgs"))
    point_dedicated = sdk._create_point(
        "statement", "Paying orgs claim (Point writer)",
        **quantity_props(15, unit="orgs"))
    obj_id, point_id = obj["id"], point["id"]
    point_dedicated_id = point_dedicated["id"]

    sdk.update_knowledge(obj_id, quantityMinor=19)
    sdk.update_knowledge(point_id, quantityMinor=19)
    sdk._update_point(point_dedicated_id, quantityMinor=19)

    assert _components(sdk, "Object", "id", obj_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_dedicated_id) == (
        19, 0, "orgs")

    records = _journal(journal)
    obj_mut = [r for r in records
               if r.get("type") == "EntityMutated"
               and r.get("id") == obj_id]
    pt_rev = [r for r in records
              if r.get("type") == "PointRevised"
              and r.get("id") == point_id]
    pt_dedicated_rev = [r for r in records
                        if r.get("type") == "PointRevised"
                        and r.get("id") == point_dedicated_id]
    assert len(obj_mut) == 1
    assert obj_mut[0]["state"]["quantityMinor"] == 19
    assert len(pt_rev) == 1 and pt_rev[0]["quantityMinor"] == 19
    assert len(pt_dedicated_rev) == 1
    assert pt_dedicated_rev[0]["quantityMinor"] == 19
    for point_key in (point_id, point_dedicated_id):
        assert len([r for r in records
                    if r.get("type") == "PointRevised"
                    and r.get("id") == point_key]) == 1, (
            "a valid Point edit must produce exactly one revision record")
        assert not [r for r in records
                    if r.get("type") == "EntityMutated"
                    and r.get("id") == point_key], (
            "the Point update must not double-journal via EntityMutated")

    before = len(_journal(journal))
    with pytest.raises(QuantityValueError):
        sdk._update_point(point_dedicated_id, unit=None)
    assert _components(sdk, "Point", "id", point_dedicated_id) == (
        19, 0, "orgs")
    assert len(_journal(journal)) == before

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Object", "id", obj_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_dedicated_id) == (
        19, 0, "orgs")


def test_reading_event_value_is_immutable_and_correction_appends(q_env):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    observation_time = "2026-12-12T00:00:00Z"
    old = _reading(sdk, indicator["id"], 15, at=observation_time)
    old_id = old["id"]
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0

    before = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, quantityMinor=19)
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, **quantity_props(19, unit="orgs"))

    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0
    assert len(_journal(journal)) == before, (
        "refused reading value edit must append nothing to the journal")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0

    # Supported correction: the SAME observation time, a NEW reading Event,
    # and a separate lifecycle status mutation (no Event-to-Event edge).
    new = _reading(sdk, indicator["id"], 19, at=observation_time,
                   name="correction")
    new_id = new["id"]
    sdk.update_knowledge(old_id, status="superseded")
    old_node = _node(sdk, "Event", "id", old_id)
    assert old_node["quantityMinor"] == 15 and old_node["status"] == "superseded"
    assert _components(sdk, "Event", "id", new_id) == (19, 0, "orgs")
    live = latest_readings(sdk, indicator["id"])
    assert [r.value for r in live] == [19.0], live

    # Reclassification followed by an edit cannot rewrite the prior reading.
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, eventKind="meeting")
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
    after_reclass = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, quantityMinor=19)
    assert len(_journal(journal)) == after_reclass

    # An old revision cannot acquire a new value later, incl. with status.
    for bad in ({"quantityMinor": 19}, {"status": "live", "quantityMinor": 19}):
        with pytest.raises(ReadingValueImmutableError):
            sdk.update_knowledge(old_id, **bad)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _components(sdk, "Event", "id", new_id) == (19, 0, "orgs")
    assert [r.value for r in latest_readings(sdk, indicator["id"])] == [19.0]


def test_legacy_eventid_only_target_is_refused_without_writing(q_env):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    ev = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    ev_id = ev["id"]
    proj = sdk._get_proj()
    # Seed a real journal record, then shape ONLY the disposable projection into
    # the pre-#15734 legacy identity (eventId present, id absent).
    with _replay_write_scope():
        proj.g.query("MATCH (e:Event {id:$id}) SET e.id = NULL",
                     params={"id": ev_id})
    rows = proj.g.ro_query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.id, e.eventId, "
        "e.quantityMinor, e.unit", params={"eid": ev_id}).result_set
    assert len(rows) == 1 and rows[0][0] is None and rows[0][1] == ev_id

    before = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(ev_id, quantityMinor=19)
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(ev_id, unit=None)
    row = proj.g.ro_query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.quantityMinor, "
        "e.quantityExponent, e.unit", params={"eid": ev_id}).result_set[0]
    assert tuple(row) == (15, 0, "orgs")
    assert len(_journal(journal)) == before

    proj.rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", ev_id) == (15, 0, "orgs")

    # A non-reading legacy Event with only eventId still reaches the quantity
    # gate through the same literal Event/eventId probe branch.
    ordinary = sdk._create_event("Legacy ordinary", "meeting",
                                 **quantity_props(15, unit="orgs"))
    ordinary_id = ordinary["id"]
    with _replay_write_scope():
        proj.g.query("MATCH (e:Event {id:$id}) SET e.id = NULL",
                     params={"id": ordinary_id})
    before = len(_journal(journal))
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(ordinary_id, unit=None)
    row = proj.g.ro_query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.quantityMinor, "
        "e.quantityExponent, e.unit", params={"eid": ordinary_id}).result_set[0]
    assert tuple(row) == (15, 0, "orgs")
    assert len(_journal(journal)) == before


def test_direct_event_api_and_emit_belief_refuse_reading_value_edits(
        q_env, tmp_path):
    sdk, _events, _journal_path = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    ev = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    ev_id = ev["id"]
    api_log = tmp_path / "api-events.jsonl"
    api = EventAPI(EventLog(str(api_log)), initiated_by="extractor",
                   projection=sdk._get_proj())

    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", id=ev_id, eventKind="measurement",
                  **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state=quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state={"unit": None})
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EntityMutated", id=ev_id, label="Event", op="revise",
                  state={"quantityMinor": 19, "quantityExponent": 0,
                         "unit": "orgs"})
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state={"eventKind": "meeting"})
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EntityMutated", id=ev_id, label="Event", op="revise",
                  state={"eventKind": "meeting"})

    assert _components(sdk, "Event", "id", ev_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", ev_id)["eventKind"] == "measurement"
    assert _journal(api_log) == [], (
        "a refused Event API reading edit must append nothing")

    # Authorized lifecycle change and a fresh reading Event still work.
    api.emit_belief("EntityMutated", id=ev_id, label="Event", op="restatus",
                    state={"status": "superseded"})
    node = _node(sdk, "Event", "id", ev_id)
    assert node["status"] == "superseded"
    assert _components(sdk, "Event", "id", ev_id) == (15, 0, "orgs")
    assert len(_journal(api_log)) == 1

    api.add_event("ev_api_fresh", "measurement",
                  **quantity_props(19, unit="orgs"))
    assert _components(sdk, "Event", "eventId", "ev_api_fresh") == (
        19, 0, "orgs")
    assert len(_journal(api_log)) == 2

    # An ordinary Event still reaches the merged-state quantity gate.
    ordinary = sdk._create_event("Ordinary event", "meeting",
                                 **quantity_props(15, unit="orgs"))
    before = len(_journal(api_log))
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=ordinary["id"], label="Event",
                        op="revise", state={"unit": None})
    assert _components(sdk, "Event", "id", ordinary["id"]) == (15, 0, "orgs")
    assert len(_journal(api_log)) == before


def test_event_api_payload_walk_refuses_nested_malformed_quantity(tmp_path):
    api = EventAPI(EventLog(str(tmp_path / "walk-events.jsonl")),
                   initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        api._emit("EventRecorded", event={"quantityMinor": 10})
    with pytest.raises(QuantityValueError):
        api.emit_belief("EventRecorded",
                        uses=[{"quantityMinor": 10, "unit": "orgs"}])
    assert _journal(tmp_path / "walk-events.jsonl") == []


def test_reopened_journal_without_projection_withholds_reading_edits(
        q_env, tmp_path):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    observation_time = "2026-12-12T00:00:00Z"
    old = _reading(sdk, indicator["id"], 15, at=observation_time)
    old_id = old["id"]
    ordinary = sdk._create_event("Ordinary event", "meeting",
                                 **quantity_props(15, unit="orgs"))
    ordinary_id = ordinary["id"]
    before = len(_journal(journal))

    # Reopen the SAME journal with a fresh EventAPI and no projection: prior
    # state can only come from the journal.
    api = EventAPI(EventLog(str(journal)), initiated_by="extractor")
    with pytest.raises(ReadingValueImmutableError):
        api.add_event(old_id, "measurement", **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=old_id, label="Event", op="revise",
                        state=quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EntityMutated", id=old_id, label="Event", op="revise",
                  state=quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=old_id, label="Event", op="revise",
                        state={"unit": None})
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", id=old_id, eventKind="measurement",
                  **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=old_id, label="Event", op="revise",
                        state={"eventKind": "meeting"})
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=ordinary_id, label="Event",
                        op="revise", state={"unit": None})

    assert len(_journal(journal)) == before, (
        "a refused Event API edit must append nothing to the seeded journal")
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _components(sdk, "Event", "id", ordinary_id) == (15, 0, "orgs")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0
    assert _components(sdk, "Event", "id", ordinary_id) == (15, 0, "orgs")

    # Fresh creation, an authorized lifecycle change and a well-formed
    # ordinary Event edit are still admitted and survive rebuild.
    api.add_event("ev_api_journal_fresh", "measurement",
                  **quantity_props(19, unit="orgs"))
    api.emit_belief("EntityMutated", id=old_id, label="Event", op="restatus",
                    state={"status": "superseded"})
    api.emit_belief("EntityMutated", id=ordinary_id, label="Event",
                    op="revise", state=quantity_props(19, unit="orgs"))
    assert len(_journal(journal)) == before + 3

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _components(sdk, "Event", "id", ordinary_id) == (19, 0, "orgs")
    assert _components(sdk, "Event", "id", "ev_api_journal_fresh") == (
        19, 0, "orgs")

    # A log whose prior state cannot be established withholds a value write.
    class _AppendOnlyLog:
        def __init__(self):
            self.records = []

        def append(self, record):
            self.records.append(record)

    blind = EventAPI(_AppendOnlyLog(), initiated_by="extractor")
    with pytest.raises(ReadingValueImmutableError):
        blind.add_event("ev_blind", "measurement",
                        **quantity_props(15, unit="orgs"))
    assert blind.log.records == []

    # A journal created entirely by EventAPI.add_event (no projection) is the
    # same prior state on reopen.
    api_seed_log = tmp_path / "api-seeded.jsonl"
    seeder = EventAPI(EventLog(str(api_seed_log)), initiated_by="extractor")
    seeder.add_event("ev_seeded", "measurement",
                     **quantity_props(15, unit="orgs"))
    reopened = EventAPI(EventLog(str(api_seed_log)), initiated_by="extractor")
    with pytest.raises(ReadingValueImmutableError):
        reopened.add_event("ev_seeded", "measurement",
                           **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        reopened.emit_belief("EntityMutated", id="ev_seeded", label="Event",
                             op="revise", state={"unit": None})
    assert len(_journal(api_seed_log)) == 1


def test_delayed_writer_across_competing_correction_cannot_rewrite_winner(
        q_env, monkeypatch):
    import tortoise.sdk as sdk_module

    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    observation_time = "2026-12-12T00:00:00Z"
    old = _reading(sdk, indicator["id"], 15, at=observation_time)
    old_id = old["id"]

    real_guard = sdk_module._refuse_reading_value_update
    state = {"delayed": False, "winner_id": None}

    def delayed_guard(g, props, *, node_id, door, label="", keys=None):
        if (node_id == old_id and "quantityMinor" in props
                and not state["delayed"]):
            # The delayed writer is paused across a competing commit: a
            # same-observation-time correction lands and retires the old
            # reading before this writer's prior-state read runs.
            state["delayed"] = True
            winner = _reading(sdk, indicator["id"], 19, at=observation_time,
                              name="correction")
            state["winner_id"] = winner["id"]
            sdk.update_knowledge(old_id, status="superseded")
        return real_guard(g, props, node_id=node_id, door=door, label=label,
                          keys=keys)

    monkeypatch.setattr(sdk_module, "_refuse_reading_value_update",
                        delayed_guard)
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, quantityMinor=17)

    winner_id = state["winner_id"]
    assert winner_id
    assert state["delayed"], "the competing commit must have run while delayed"
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _components(sdk, "Event", "id", winner_id) == (19, 0, "orgs")
    assert [r.value for r in latest_readings(sdk, indicator["id"])] == [19.0]
    assert not [r for r in _journal(journal) if r.get("quantityMinor") == 17]

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _components(sdk, "Event", "id", winner_id) == (19, 0, "orgs")
    assert [r.value for r in latest_readings(sdk, indicator["id"])] == [19.0]
