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
    for label, node_id in (("Object", obj["id"]), ("Point", point["id"])):
        node = _node(sdk, label, "id", node_id)
        assert (node["quantityMinor"], node["unit"]) == (42, "orgs")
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
    obj_id, point_id = obj["id"], point["id"]

    sdk.update_knowledge(obj_id, quantityMinor=19)
    sdk.update_knowledge(point_id, quantityMinor=19)

    for label, key, value in (("Object", "id", obj_id),
                              ("Point", "id", point_id)):
        node = _node(sdk, label, key, value)
        assert (node["quantityMinor"], node["quantityExponent"],
                node["unit"]) == (19, 0, "orgs")

    records = _journal(journal)
    obj_mut = [r for r in records
               if r.get("type") == "EntityMutated"
               and r.get("id") == obj_id]
    pt_rev = [r for r in records
              if r.get("type") == "PointRevised"
              and r.get("id") == point_id]
    assert len(obj_mut) == 1
    assert obj_mut[0]["state"]["quantityMinor"] == 19
    assert len(pt_rev) == 1 and pt_rev[0]["quantityMinor"] == 19
    assert not [r for r in records
                if r.get("type") == "EntityMutated"
                and r.get("id") == point_id], (
        "the Point update must not double-journal via EntityMutated")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    for label, key, value in (("Object", "id", obj_id),
                              ("Point", "id", point_id)):
        node = _node(sdk, label, key, value)
        assert (node["quantityMinor"], node["quantityExponent"],
                node["unit"]) == (19, 0, "orgs"), (
            f"the ordinary {label} quantity edit was lost on replay")


def test_reading_event_value_is_immutable_and_correction_appends(q_env):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0

    before = len(_journal(journal))
    with pytest.raises(ValueError, match="immutable in place"):
        sdk.update_knowledge(old_id, quantityMinor=19)
    with pytest.raises(ValueError, match="immutable in place"):
        sdk.update_knowledge(old_id, **quantity_props(19, unit="orgs"))

    node = _node(sdk, "Event", "id", old_id)
    assert (node["quantityMinor"], node["quantityExponent"], node["unit"]) == (
        15, 0, "orgs")
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0
    assert len(_journal(journal)) == before, (
        "refused reading value edit must append nothing to the journal")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    node = _node(sdk, "Event", "id", old_id)
    assert node["quantityMinor"] == 15
    assert latest_readings(sdk, indicator["id"])[0].value == 15.0

    # Supported correction: append a new reading Event, retire the old one with
    # a separate lifecycle status mutation (no Event-to-Event edge).
    new = _reading(sdk, indicator["id"], 19, at="2026-12-13T00:00:00Z",
                   name="correction")
    new_id = new["id"]
    sdk.update_knowledge(old_id, status="superseded")
    old_node = _node(sdk, "Event", "id", old_id)
    new_node = _node(sdk, "Event", "id", new_id)
    assert old_node["quantityMinor"] == 15 and old_node["status"] == "superseded"
    assert new_node["quantityMinor"] == 19
    live = latest_readings(sdk, indicator["id"])
    assert [r.value for r in live] == [19.0], live

    # An old revision cannot acquire a new value later, incl. with status.
    for bad in ({"quantityMinor": 19}, {"status": "live", "quantityMinor": 19}):
        with pytest.raises(ValueError, match="immutable in place"):
            sdk.update_knowledge(old_id, **bad)
    assert _node(sdk, "Event", "id", old_id)["quantityMinor"] == 15
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _node(sdk, "Event", "id", old_id)["quantityMinor"] == 15
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _node(sdk, "Event", "id", new_id)["quantityMinor"] == 19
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
    with pytest.raises(ValueError, match="immutable in place"):
        sdk.update_knowledge(ev_id, quantityMinor=19)
    with pytest.raises(ValueError):
        sdk.update_knowledge(ev_id, unit=None)
    row = proj.g.ro_query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.quantityMinor, e.unit",
        params={"eid": ev_id}).result_set[0]
    assert tuple(row) == (15, "orgs")
    assert len(_journal(journal)) == before

    proj.rebuild_all(str(events), confirm_destructive=True)
    node = _node(sdk, "Event", "id", ev_id)
    assert node["quantityMinor"] == 15 and node["unit"] == "orgs"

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
        "MATCH (e:Event {eventId:$eid}) RETURN e.quantityMinor, e.unit",
        params={"eid": ordinary_id}).result_set[0]
    assert tuple(row) == (15, "orgs")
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

    with pytest.raises(ValueError, match="immutable in place"):
        api._emit("EventRecorded", id=ev_id, eventKind="measurement",
                  **quantity_props(19, unit="orgs"))
    with pytest.raises(ValueError, match="immutable in place"):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state=quantity_props(19, unit="orgs"))
    with pytest.raises(ValueError, match="immutable in place"):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state={"unit": None})
    with pytest.raises(ValueError, match="immutable in place"):
        api._emit("EntityMutated", id=ev_id, label="Event", op="revise",
                  state={"quantityMinor": 19, "quantityExponent": 0,
                         "unit": "orgs"})

    node = _node(sdk, "Event", "id", ev_id)
    assert (node["quantityMinor"], node["quantityExponent"], node["unit"]) == (
        15, 0, "orgs")
    assert _journal(api_log) == [], (
        "a refused Event API reading edit must append nothing")

    # Authorized lifecycle change and a fresh reading Event still work.
    node_before = dict(node)
    api.emit_belief("EntityMutated", id=ev_id, label="Event", op="restatus",
                    state={"status": "superseded"})
    node = _node(sdk, "Event", "id", ev_id)
    assert node["status"] == "superseded"
    assert node["quantityMinor"] == node_before["quantityMinor"] == 15
    assert len(_journal(api_log)) == 1

    api.add_event("ev_api_fresh", "measurement",
                  **quantity_props(19, unit="orgs"))
    fresh = _node(sdk, "Event", "eventId", "ev_api_fresh")
    assert fresh["quantityMinor"] == 19


def test_event_api_payload_walk_refuses_nested_malformed_quantity(tmp_path):
    api = EventAPI(EventLog(str(tmp_path / "walk-events.jsonl")),
                   initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        api._emit("EventRecorded", event={"quantityMinor": 10})
    with pytest.raises(QuantityValueError):
        api.emit_belief("EventRecorded",
                        uses=[{"quantityMinor": 10, "unit": "orgs"}])
    assert _journal(tmp_path / "walk-events.jsonl") == []
