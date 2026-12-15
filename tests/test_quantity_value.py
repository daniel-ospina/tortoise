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
import threading
import time
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.api import EventAPI
from tortoise.goal_judgement import _decode_reading_row, latest_readings
from tortoise.live import ReadingValueImmutableError, reading_event_lock_for
from tortoise.log import EventLog
from tortoise.money import money_props
from tortoise.percent import PercentValueError
from tortoise.projection import _replay_write_scope, fold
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
    before_reclass = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, eventKind="meeting")
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
    assert len(_journal(journal)) == before_reclass, (
        "a refused reclassification must append nothing to the journal")
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(old_id, quantityMinor=19)
    assert len(_journal(journal)) == before_reclass

    # An old revision cannot acquire a new value later, incl. with status.
    for bad in ({"quantityMinor": 19}, {"status": "live", "quantityMinor": 19}):
        with pytest.raises(ReadingValueImmutableError):
            sdk.update_knowledge(old_id, **bad)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"

    # `create_entity("event", _server_id=<existing reading id>)` is the SAME
    # `_create_entity` door as `_create_event`; it refuses the in-place value
    # edit on the existing reading too, leaving the journal unchanged.
    before_create = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.create_entity("event", "correction", _server_id=old_id,
                          eventKind="measurement",
                          **quantity_props(19, unit="orgs"))
    assert len(_journal(journal)) == before_create
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["status"] == "superseded"
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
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

    # `create_entity("event", _server_id=legacy_eventId)` is the SAME `_create_entity`
    # door as `_create_event`; it probes BOTH `id` and `eventId`, so the in-place
    # value edit on the legacy reading is refused too.
    with pytest.raises(ReadingValueImmutableError):
        sdk.create_entity("event", "correction", _server_id=ev_id,
                          eventKind="measurement",
                          **quantity_props(19, unit="orgs"))
    assert len(_journal(journal)) == before, (
        "a refused create_entity reading edit must append nothing to the journal")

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
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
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
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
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
    # A state op can reclassify a reading away from `measurement` (value-
    # adjacent), so an unreadable journal refuses it even with no value field
    # present (`is_state_op` — the eventKind-only exception does NOT apply to
    # `EntityMutated`).
    with pytest.raises(ReadingValueImmutableError):
        blind.emit_belief("EntityMutated", id="ev_blind", label="Event",
                          op="revise", state={"eventKind": "meeting"})
    assert blind.log.records == []
    # The eventKind-only exception IS strictly for a fresh EventRecorded
    # creation: a value-less fresh creation is admitted on a blind log.
    blind.add_event("ev_blind_ok", "measurement")
    assert len(blind.log.records) == 1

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


def test_delayed_writer_across_competing_correction_cannot_rewrite_winner(q_env):
    sdk, events, journal = q_env
    proj = sdk._get_proj()
    # Two REAL threads race a fresh-Event create on the SAME deterministic id
    # (15 vs 19). The per-id lock must SERIALIZE the read→write window: Thread 1
    # commits 15, then Thread 2 reads the committed 15 and raises
    # ReadingValueImmutableError — it must never interleave its guard read
    # before Thread 1's commit. Interpose at `proj.g.ro_query` so Thread 1
    # pauses AFTER its guard read but BEFORE `proj.apply`; then assert Thread 2
    # BLOCKS (it never reaches `ro_query`) until Thread 1 commits. Deleting
    # `reading_event_lock_for` from the write door lets Thread 2 reach
    # `ro_query` while Thread 1 is paused and the assertion fails.
    race_id = "race-ev-1"
    real_ro_query = type(proj.g).ro_query
    guard_read = threading.Event()
    release = threading.Event()
    guard_calls = {"n": 0}

    def _ro_query(self, *args, **kwargs):
        cypher = args[0] if args else kwargs.get("cypher", "")
        is_guard = cypher.startswith("MATCH (n:Event {id:$id})")
        if is_guard:
            guard_calls["n"] += 1
        result = real_ro_query(self, *args, **kwargs)
        if is_guard and not guard_read.is_set():
            guard_read.set()
            release.wait(timeout=10)
        return result

    # `_GuardedGraph` is a `__slots__` class with `ro_query` as a METHOD, so it
    # cannot be patched as an instance attribute — patch the class instead.
    patcher = mock.patch.object(type(proj.g), "ro_query", _ro_query)
    patcher.start()
    results = {}
    try:
        def _create_15():
            sdk.create_entity("event", "race reading", _server_id=race_id,
                              eventKind="measurement",
                              **quantity_props(15, unit="orgs"))

        def _create_19():
            try:
                sdk.create_entity("event", "race reading", _server_id=race_id,
                                  eventKind="measurement",
                                  **quantity_props(19, unit="orgs"))
            except ReadingValueImmutableError:
                results["edit"] = "refused"
            else:
                results["edit"] = "admitted"

        t1 = threading.Thread(target=_create_15)
        t1.start()
        assert guard_read.wait(timeout=10), (
            "Thread 1 never reached its guard read")
        t2 = threading.Thread(target=_create_19)
        t2.start()
        # Thread 2 must be BLOCKED on reading_event_lock_for, not inside the
        # guard read — poll for a beat: if it reaches `_EVENT_ID_VALUE_PROBE`
        # the lock was not held and the assertion fails.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and guard_calls["n"] == 1:
            time.sleep(0.01)
        assert guard_calls["n"] == 1, (
            "Thread 2 must block on reading_event_lock_for, not reach ro_query")
        release.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
    finally:
        patcher.stop()

    assert not t1.is_alive() and not t2.is_alive()
    assert results["edit"] == "refused", (
        "the delayed writer must not rewrite a reading's value in place")
    assert _components(sdk, "Event", "id", race_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", race_id)["eventKind"] == "measurement"
    assert not [r for r in _journal(journal) if r.get("quantityMinor") == 19]

    # The lock is keyed by base-`str` content: a `str` subclass naming the same
    # id resolves to the SAME lock as the plain `str`.
    assert reading_event_lock_for(_KHash("ev")) is reading_event_lock_for("ev")

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Event", "id", race_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", race_id)["eventKind"] == "measurement"


def test_point_reading_value_is_immutable(q_env):
    sdk, _events, journal = q_env
    # A Point carrying a `measurement` kind is a reading the same as an Event;
    # an in-place value edit is refused through the `:Point` probe.
    point = sdk._create_point("statement", "Reading point",
                              **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(point["id"], eventKind="measurement")
    assert _node(sdk, "Point", "id", point["id"])["eventKind"] == "measurement"
    before = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk._update_point(point["id"], quantityMinor=19)
    assert _components(sdk, "Point", "id", point["id"]) == (15, 0, "orgs")
    assert len(_journal(journal)) == before


def test_update_time_verbatim_clash(q_env):
    sdk, _events, _journal = q_env
    # A carrier holding a money value whose evidence is then overwritten by a
    # percent value's `verbatim` is refused at update time (shared evidence).
    from tortoise.percent import percent_props
    point = sdk._create_point(
        "statement", "Money point",
        **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"))
    with pytest.raises(PercentValueError):
        sdk._update_point(point["id"], **percent_props(1200, verbatim="12%"))
    node = _node(sdk, "Point", "id", point["id"])
    assert node.get("verbatim") == "$19"

    # A stored QUANTITY whose evidence is overwritten by a money or percent
    # `verbatim` is refused the same way (the stored shape decides the clash).
    q_point = sdk._create_point(
        "statement", "Quantity point", **quantity_props(15, unit="orgs"))
    with pytest.raises((PercentValueError, QuantityValueError)):
        sdk._update_point(q_point["id"],
                          **money_props(1900, "USD", minor_unit_exponent=2,
                                        verbatim="$19"))
    with pytest.raises((PercentValueError, QuantityValueError)):
        sdk._update_point(q_point["id"],
                          **percent_props(1200, verbatim="12%"))
    assert _components(sdk, "Point", "id", q_point["id"]) == (15, 0, "orgs")

    # A stored MONEY updated with a quantity `verbatim` is refused too.
    m_point = sdk._create_point(
        "statement", "Money point 2",
        **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"))
    with pytest.raises((PercentValueError, QuantityValueError)):
        sdk._update_point(m_point["id"],
                          **quantity_props(15, unit="orgs", verbatim="15 orgs"))
    node = _node(sdk, "Point", "id", m_point["id"])
    assert node.get("verbatim") == "$19"


def test_latest_readings_decodes_scaled_quantity(q_env):
    sdk, _events, _journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    at = "2026-12-12T00:00:00Z"
    sdk._create_event(
        "scaled reading", "measurement", aboutObject=indicator["id"],
        startedAt=at,
        **quantity_props(42, unit="orgs", quantity_exponent=2))
    live = latest_readings(sdk, indicator["id"])
    assert len(live) == 1
    assert live[0].value == 0.42
    assert live[0].unit == "orgs"
    assert live[0].reading_id


def test_decode_reading_row_edge_cases():
    # 12-column row (id(e), e.id, value, unit, startedAt, createdAt,
    # amountMinor, minorUnitExponent, currency, basisPoints, quantityMinor,
    # quantityExponent).
    def row(**over):
        base = [0, "r1", None, None, None, None, None, None, None, None,
                None, None]
        for idx, key in enumerate(("_id", "id", "value", "unit", "startedAt",
                                   "createdAt", "amountMinor",
                                   "minorUnitExponent", "currency",
                                   "basisPoints", "quantityMinor",
                                   "quantityExponent")):
            if key in over:
                base[idx] = over[key]
        return base

    # quantity with a non-zero exponent scales and keeps its unit.
    value, unit = _decode_reading_row(
        row(quantityMinor=42, quantityExponent=2, unit="orgs"))
    assert (value, unit) == (0.42, "orgs")

    # a quantity exponent outside 0..9 is refused (no half-quantity).
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=10, unit="orgs"))[0] is None

    # a quantity with no unit is refused.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=0))[0] is None

    # a non-int (float) exponent decodes to None rather than truncating.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=1.5, unit="orgs"))[0] is None

    # a huge negative exponent underflows to ZeroDivisionError → None.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=-1000, unit="orgs"))[0] is None

    # a NEGATIVE in-range exponent is still out of the 0..9 bound → None.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=-1, unit="orgs"))[0] is None

    # an EMPTY unit is a half-quantity → None.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=0, unit=""))[0] is None

    # a NON-STR unit is a half-quantity → None.
    assert _decode_reading_row(
        row(quantityMinor=1, quantityExponent=0, unit=123))[0] is None

    # a basisPoints so large `float()` raises OverflowError → None (never a
    # crash on the row walk).
    assert _decode_reading_row(row(basisPoints=10 ** 400))[0] is None

    # scalar value still wins over any structural field.
    value, unit = _decode_reading_row(row(value=7, unit="minutes"))
    assert (value, unit) == (7.0, "minutes")

    # …even when every structural column is ALSO populated (precedence holds
    # over a well-formed money/percent/quantity set).
    value, unit = _decode_reading_row(
        row(value=7, unit="minutes", amountMinor=1900, minorUnitExponent=2,
            currency="USD", basisPoints=1200, quantityMinor=42,
            quantityExponent=2))
    assert (value, unit) == (7.0, "minutes")


def test_event_recorded_omitting_eventkind_preserves_measurement(q_env):
    sdk, _events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    # Reopen the SAME journal with a fresh EventAPI and NO projection: prior
    # state comes from the journal alone. A re-emit of the existing measurement
    # Event omitting `eventKind` must not strip `measurement` (which would
    # unlock a later ordinary-Event value edit) — proven by a follow-up
    # in-place value edit being refused from the reconstructed journal state.
    api = EventAPI(EventLog(str(journal)), initiated_by="extractor")
    api._emit("EventRecorded", {"id": old_id,
                                "quantityMinor": 15, "quantityExponent": 0,
                                "unit": "orgs"})
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", {"id": old_id, "eventKind": "measurement",
                                    **quantity_props(19, unit="orgs")})
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")


def test_emit_split_event_recorded_and_positional_point(q_env, tmp_path):
    sdk, _events, _jp = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    api = EventAPI(EventLog(str(tmp_path / "split-events.jsonl")),
                   initiated_by="extractor", projection=sdk._get_proj())
    # A SPLIT EventRecorded shape against an EXISTING reading Event: `id` /
    # `eventKind` positionally and the reading-value fields in the kwargs — the
    # spliced guard (`_er_guards`) must see the combined map and refuse the
    # in-place value edit on the reading.
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", {"id": old_id,
                                    "eventKind": "measurement"},
                  **quantity_props(19, unit="orgs"))
    # The REVERSE split (value fields positionally, id/eventKind in kwargs).
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", quantity_props(19, unit="orgs"),
                  id=old_id, eventKind="measurement")
    # A NESTED `event` dict (the fold's `event.get("event", event)` unwrap).
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded",
                  {"event": {"id": old_id, "eventKind": "measurement",
                             **quantity_props(19, unit="orgs")}})
    assert _journal(tmp_path / "split-events.jsonl") == []
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"


def test_journal_event_value_state_unwraps_point_and_delete(tmp_path):
    from tortoise.api import _journal_event_value_state
    log = EventLog(str(tmp_path / "j.jsonl"))
    log.append({"type": "EventRecorded", "id": "ev",
                "eventKind": "measurement", "quantityMinor": 15,
                "quantityExponent": 0, "unit": "orgs"})
    state = _journal_event_value_state(log, "ev")
    assert state["eventKind"] == "measurement"
    assert state["quantityMinor"] == 15 and state["unit"] == "orgs"
    # A label-LESS delete whose fields ride under a nested `point` dict (the
    # `_norm` splice shape) is an id-wide delete: the prior state is cleared.
    log.append({"type": "EntityMutated", "id": "ev",
                "point": {"op": "delete"}})
    assert _journal_event_value_state(log, "ev") is None


def test_journal_event_value_state_canonical_non_event_delete_is_not_id_wide(
        tmp_path):
    from tortoise.api import _journal_event_value_state
    log = EventLog(str(tmp_path / "j2.jsonl"))
    log.append({"type": "EventRecorded", "id": "ev",
                "eventKind": "measurement", "quantityMinor": 15,
                "quantityExponent": 0, "unit": "orgs"})
    # A CANONICAL non-Event delete (`label="Object"`) deletes only that kind —
    # the `:Event` is untouched, so the prior reading state survives (only a
    # label-LESS / non-canonical record clears id-wide).
    log.append({"type": "EntityMutated", "id": "ev", "label": "Object",
                "op": "delete"})
    state = _journal_event_value_state(log, "ev")
    assert state is not None
    assert state["eventKind"] == "measurement"
    assert state["quantityMinor"] == 15


def test_degrade_read_fails_closed_when_state_unknowable(q_env, tmp_path):
    sdk, _events, _journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    api_log = tmp_path / "api-events.jsonl"
    log = EventLog(str(api_log))
    api = EventAPI(log, initiated_by="extractor", projection=sdk._get_proj())

    class _Boom:
        def ro_query(self, *a, **k):
            raise OSError("transient graph read failure")

    real_g = sdk._get_proj().g
    try:
        sdk._get_proj().g = _Boom()
        # A transient graph read failure under `degrade_read` must fail CLOSED
        # (fall back to the journal, then withhold), not return None and admit.
        with pytest.raises(ReadingValueImmutableError):
            api.emit_belief("EntityMutated", id=old_id, label="Event",
                            op="revise", state=quantity_props(19, unit="orgs"))
    finally:
        sdk._get_proj().g = real_g
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")


def test_create_source_quantity_and_shared_evidence(q_env):
    sdk, _events, _journal = q_env
    # A malformed quantity (mantissa with no unit) is refused at the
    # `_skip_sanitize` Source seam.
    with pytest.raises(QuantityValueError):
        sdk._create_source("https://x.example/a", "document",
                           quantityMinor=10)
    # One `verbatim` beside two value shapes is refused there too.
    with pytest.raises((PercentValueError, QuantityValueError)):
        sdk._create_source(
            "https://x.example/b", "document",
            **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"),
            **quantity_props(1, unit="orgs"))


def test_bare_entity_mutated_unit_none_on_non_event_target(q_env, tmp_path):
    sdk, _events, _jp = q_env
    obj = sdk._create_object("Tranche", "indicator",
                             **quantity_props(42, unit="orgs"))
    api_log = tmp_path / "api-events.jsonl"
    api = EventAPI(EventLog(str(api_log)), initiated_by="extractor",
                   projection=sdk._get_proj())
    # A bare `unit=None` state op on a non-Event quantity-bearing node strips
    # one third of the value and is refused at the Event API seam.
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=obj["id"], label="Object",
                        op="revise", state={"unit": None})
    with pytest.raises(QuantityValueError):
        api._emit("EntityMutated", {"id": obj["id"], "label": "Object",
                                    "op": "revise", "state": {"unit": None}})
    assert _components(sdk, "Object", "id", obj["id"]) == (42, 0, "orgs")
    assert _journal(api_log) == []


def test_rebuild_all_same_id_point_added_reemit_and_recreate_parity(q_env):
    sdk, events, journal = q_env
    point = sdk._create_point("statement", "Quantity point",
                              **quantity_props(15, unit="orgs"))
    pid = point["id"]
    # A PointRevised that carries the derived-only `verbatim` evidence field.
    sdk._update_point(pid, **quantity_props(19, unit="orgs",
                                            verbatim="19 orgs"))
    assert _components(sdk, "Point", "id", pid) == (19, 0, "orgs")
    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"

    # A later same-file PointAdded re-emit that OMITS `verbatim` (a subset
    # carrier) must not suppress the earlier PointRevised's `verbatim` — the
    # shared quantity anchor (R2) dropped ALL four fields on rebuild, so the
    # live-valid `verbatim` vanished; the per-property anchor (R3) suppresses
    # only the three the re-emit actually wrote. `25` (not `19`) so the re-emit
    # is visibly a DIFFERENT quantity write, not a byte-repeat of the revise.
    reemit = {"type": "PointAdded", "point": {
        "id": pid, "content": "Quantity point",
        "quantityMinor": 25, "quantityExponent": 0, "unit": "orgs",
        "status": "live"}}
    with _replay_write_scope():
        sdk._get_proj().apply(reemit)
    with journal.open("a") as f:
        f.write(json.dumps(reemit) + "\n")

    # live: the MERGE keeps `verbatim` and moves the quantity to 25.
    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"
    assert _components(sdk, "Point", "id", pid) == (25, 0, "orgs")
    # fold: the pure journal fold keeps it too.
    folded_reemit = fold(_journal(journal))[pid]
    assert folded_reemit.get("verbatim") == "19 orgs"
    assert folded_reemit.get("quantityMinor") == 25
    # rebuild_all: the graph rebuild keeps it (the per-property anchor).
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", pid) == (25, 0, "orgs")
    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"

    # A hard delete → recreate tail: id-wide delete, then a recreate carrying
    # NO quantity fields (the evidence AND the quantity died with the deleted
    # node, and the recreate does not resurrect either — Pass-1a's `is_recreate`
    # wipe is observable, not masked by a quantity that happens to match).
    delete = {"type": "EntityMutated", "id": pid, "op": "delete"}
    recreate = {"type": "PointAdded", "point": {
        "id": pid, "content": "Quantity point", "status": "live"}}
    with _replay_write_scope():
        proj = sdk._get_proj()
        proj.apply(delete)
        proj.apply(recreate)
    for rec in (delete, recreate):
        with journal.open("a") as f:
            f.write(json.dumps(rec) + "\n")

    assert _components(sdk, "Point", "id", pid) == (None, None, None)
    assert _node(sdk, "Point", "id", pid).get("verbatim") is None
    folded = fold(_journal(journal))
    assert folded[pid].get("quantityMinor") is None
    assert folded[pid].get("verbatim") is None
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", pid) == (None, None, None)
    assert _node(sdk, "Point", "id", pid).get("verbatim") is None


class _KHash(str):
    """A `str` subclass whose hash lies — the `_refuse_non_str_keys` KHash trick.

    Content names a guarded field, but hash membership misses it, so every
    hash-only presence test (`"quantityMinor" in props`) reads it as absent
    while the writer files it under `str(key)`.
    """

    def __hash__(self):
        return 0x5F3A1


def test_str_subclass_and_duplicate_rendered_key_smuggling(q_env, tmp_path):
    sdk, events, _jp = q_env
    # A str-subclass key (content names the quantity field, hash lies) is filed
    # under the guarded name by the writer but missed by hash membership — the
    # renderer-union view must still grade it as a malformed quantity.
    with pytest.raises(QuantityValueError):
        sdk._create_object("Broken", "indicator",
                           **{_KHash("quantityMinor"): 10})
    # The MONEY shape is hardened the same way: a str-subclass key naming
    # `amountMinor` with no currency must not slip past hash membership.
    with pytest.raises(ValueError):
        sdk._create_object("BrokenMoney", "indicator",
                           **{_KHash("amountMinor"): 1900})
    # The PERCENT shape too, on the object door AND the `_skip_sanitize` Source
    # seam: an out-of-range `basisPoints` smuggled under a str-subclass key.
    with pytest.raises(PercentValueError):
        sdk._create_object("BrokenPercent", "indicator",
                           **{_KHash("basisPoints"): 20000})
    with pytest.raises(PercentValueError):
        sdk._create_source("https://x.example/pct", "document",
                           **{_KHash("basisPoints"): 20000})
    # A duplicate-rendered-key write (two DISTINCT keys rendering to one
    # guarded field) has an unknowable landing value and is refused.
    with pytest.raises(ValueError):
        sdk._create_object("Broken2", "indicator", quantityMinor=10,
                           quantityExponent=0, unit="orgs",
                           **{_KHash("quantityMinor"): 12})
    # A str-subclass quantity key on the UPDATE door is filed under the guarded
    # name and survives rebuild (live == replay parity).
    obj = sdk._create_object("SmuggleQty", "indicator",
                             **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(obj["id"], **{_KHash("quantityMinor"): 19})
    assert _components(sdk, "Object", "id", obj["id"]) == (19, 0, "orgs")
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Object", "id", obj["id"]) == (19, 0, "orgs")

    # EventAPI seams: a str-subclass KEY, `type_`, `op`, `label`, and an
    # `id=""` + `eventId=<reading_id>` fallback are all graded by content.
    indicator = sdk._create_object("Paying orgs", "indicator")
    ev = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    ev_id = ev["id"]
    api = EventAPI(EventLog(str(tmp_path / "smuggle.jsonl")),
                   initiated_by="extractor", projection=sdk._get_proj())
    with pytest.raises(ValueError):
        api._emit("EventRecorded", {_KHash("quantityMinor"): 10})
    # `op` smuggled under a hash-lying subclass still engages the state-op
    # guard (the journal keeps the CONTENT "revise", which is a state op).
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event",
                        op=_KHash("revise"), state={"eventKind": "meeting"})
    # `type_` smuggled under a hash-lying subclass still engages the
    # EventRecorded reading-value guard.
    with pytest.raises(ReadingValueImmutableError):
        api._emit(_KHash("EventRecorded"),
                  {"id": ev_id, "eventKind": "measurement",
                   **quantity_props(19, unit="orgs")})
    # `id=""` + `eventId=<reading_id>` resolves the SAME way `_upsert_event`
    # does: the empty id falls back to `eventId`, so the reading edit is refused.
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", {"id": "", "eventId": ev_id,
                                    "eventKind": "measurement",
                                    **quantity_props(19, unit="orgs")})
    # A str-subclass LABEL naming a canonical entity label is graded by content
    # (`_canonical_label_content`), not by hash membership.
    point = sdk._create_point("statement", "Reading point",
                              **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(point["id"], eventKind="measurement")
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=point["id"], label=_KHash("Point"),
                        op="revise", state=quantity_props(19, unit="orgs"))
    obj2 = sdk._create_object("LblObject", "indicator",
                              **quantity_props(42, unit="orgs"))
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=obj2["id"], label=_KHash("Object"),
                        op="revise", state={"unit": None})
    assert _journal(tmp_path / "smuggle.jsonl") == []


def test_event_api_point_reading_value_refusal(q_env, tmp_path):
    sdk, _events, _journal_path = q_env
    point = sdk._create_point("statement", "Reading point",
                              **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(point["id"], eventKind="measurement")
    assert _node(sdk, "Point", "id", point["id"])["eventKind"] == "measurement"
    api = EventAPI(EventLog(str(tmp_path / "pt.jsonl")), initiated_by="extractor",
                   projection=sdk._get_proj())
    # PointRevised editing a measurement `:Point` reading is refused (in-place
    # value edit), through both channels.
    with pytest.raises(ReadingValueImmutableError):
        api._emit("PointRevised", {"id": point["id"],
                                   **quantity_props(19, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("PointRevised", id=point["id"],
                        **quantity_props(19, unit="orgs"))
    # EntityMutated(label="Point") on the same reading is refused too.
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=point["id"], label="Point",
                        op="revise", state=quantity_props(19, unit="orgs"))
    assert _components(sdk, "Point", "id", point["id"]) == (15, 0, "orgs")
    assert _journal(tmp_path / "pt.jsonl") == []

    # PointRevised(unit=None) on a quantity-bearing (non-reading) Point is a
    # one-sided quantity strip and is refused.
    ordinary = sdk._create_point("statement", "Ordinary point",
                                 **quantity_props(42, unit="orgs"))
    with pytest.raises(QuantityValueError):
        api._emit("PointRevised", {"id": ordinary["id"], "unit": None})
    with pytest.raises(QuantityValueError):
        api.emit_belief("PointRevised", id=ordinary["id"], unit=None)
    assert _components(sdk, "Point", "id", ordinary["id"]) == (42, 0, "orgs")


def test_event_recorded_explicit_none_eventkind_preserves_measurement_on_replay(
        q_env):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    # An explicit `eventKind: None` in the journal is the SAME silence as an
    # omitted key: the fold preserves `measurement` (matching
    # `_journal_event_value_state`), never strips it.
    with journal.open("a") as f:
        f.write(json.dumps({"type": "EventRecorded", "id": old_id,
                            "eventKind": None, "quantityMinor": 15,
                            "quantityExponent": 0, "unit": "orgs"}) + "\n")
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _node(sdk, "Event", "id", old_id)["eventKind"] == "measurement"
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")
