"""#15910 / #16297 R1 — the ``quantity`` value shape and reading immutability.

Outcome coverage only: the shape validates and stores; an ordinary editable
entity's quantity change becomes 19 and survives journal replay; an imported
reading Event's value is immutable in place (15 survives, before and after
replay) and a correction is a NEW reading Event plus a separate status
retirement; the direct Event API refuses the same in-place edits before any
durable effect.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
import unittest.mock as mock
from collections import OrderedDict
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tests._record_driver_doubles import Psycopg2ConnectionDouble
from tortoise.allowance_gate import (
    MeterReading,
    clear_cache_fold_denial,
    enforce_allowances,
    reset_signal_state_for_tests,
)
from tortoise.api import EventAPI
from tortoise.goal_judgement import _decode_reading_row, latest_readings
from tortoise.live import ReadingValueImmutableError, reading_event_lock_for
from tortoise.log import EventLog
from tortoise.money import money_props
from tortoise.percent import PercentValueError, percent_props
from tortoise.projection import _live_write_scope, _replay_write_scope, fold
from tortoise.quantity import (
    QuantityValueError,
    quantity_props,
    read_quantity_value,
)
from tortoise.sdk import TortoiseSDK


class _KHash(str):
    """A `str` subclass whose hash lies — the `_refuse_non_str_keys` KHash trick.

    Content names a guarded field, but hash membership misses it, so every
    hash-only presence test (`"quantityMinor" in props`) reads it as absent
    while the writer files it under `str(key)`.
    """

    def __hash__(self):
        return 0x5F3A1


class _KEq(str):
    """A `str` subclass whose `__eq__` returns False for ANY plain `str`.

    A `type_`/`op` that compares unequal to its own content: without
    `_plain_str` normalisation the guards would grade a different name from the
    durable record (which keeps the base-`str` content).
    """

    def __eq__(self, other):
        return False

    __hash__ = str.__hash__


class _KLieEq(str):
    """A `str` subclass whose `__eq__` claims equality with "measurement".

    Base content is "meeting", so `_plain_content(_KLieEq("meeting"))` is
    "meeting" while `_KLieEq("meeting") == "measurement"` is True — the exact
    reclassification bypass `refuse_reading_value_change`'s `_plain_content`
    guard exists to close.
    """

    def __eq__(self, other):
        return other == "measurement"

    __hash__ = str.__hash__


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


def _node_count(sdk, label, key, value):
    return sdk._get_proj().g.ro_query(
        f"MATCH (n:{label} {{{key}:$v}}) RETURN count(n)",
        params={"v": value}).result_set[0][0]


def _reading(sdk, indicator_id, minor, *, at, name="reading"):
    return sdk._create_event(
        f"{name} {at}", "measurement",
        aboutObject=indicator_id, startedAt=at,
        **quantity_props(minor, unit="orgs"),
    )


# ── #16403 CacheFoldDenial entry, mirroring test_13829_cache_cap_at_fold ────


def _limits(**overrides) -> dict:
    return {"org_id": "team-16297", "tier": "solo", "max_points": None,
            "max_api_keys": None, "max_sessions": None, "max_users": None,
            "max_graphs": None, **overrides}


def _meter(used: float):
    def _read(_org: str) -> MeterReading:
        return MeterReading(
            used=used, measured_at=datetime.now(UTC).isoformat(),
            estimated=True, note="sampling estimate")

    return _read


_OVER_CAP = {"graph_storage": _meter(244.0)}


@pytest.fixture(autouse=True)
def _clean_cache_fold_verdict():
    reset_signal_state_for_tests()
    clear_cache_fold_denial()
    yield
    clear_cache_fold_denial()
    reset_signal_state_for_tests()


def _publish_cache_fold_denial():
    enforce_allowances(_limits(max_graph_storage_mb=77), resource="points",
                       meters=_OVER_CAP, truth_carried=True)


def test_quantity_shape_validation_and_ordinary_edit_replay(q_env):
    sdk, events, journal = q_env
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

    with pytest.raises(PercentValueError):
        sdk._create_event(
            "Clashing verbatim", "measurement",
            aboutObject=indicator["id"],
            **money_props(1900, "USD", minor_unit_exponent=2,
                          verbatim="$19"),
            **quantity_props(1, unit="orgs"),
        )

    # An ordinary editable entity's quantity change becomes 19 and survives
    # replay, through BOTH the generic knowledge door and the dedicated Point
    # writer — one revision record each, never a double-journal.
    obj2 = sdk._create_object("Tranche", "indicator",
                              **quantity_props(15, unit="orgs"))
    point2 = sdk._create_point("statement", "Paying orgs claim",
                               **quantity_props(15, unit="orgs"))
    point_dedicated = sdk._create_point(
        "statement", "Paying orgs claim (Point writer)",
        **quantity_props(15, unit="orgs"))
    obj2_id, point2_id = obj2["id"], point2["id"]
    point_dedicated_id = point_dedicated["id"]

    sdk.update_knowledge(obj2_id, quantityMinor=19)
    sdk.update_knowledge(point2_id, quantityMinor=19)
    sdk._update_point(point_dedicated_id, quantityMinor=19)

    assert _components(sdk, "Object", "id", obj2_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point2_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_dedicated_id) == (
        19, 0, "orgs")

    records = _journal(journal)
    obj_mut = [r for r in records
               if r.get("type") == "EntityMutated"
               and r.get("id") == obj2_id]
    pt_rev = [r for r in records
              if r.get("type") == "PointRevised"
              and r.get("id") == point2_id]
    pt_dedicated_rev = [r for r in records
                        if r.get("type") == "PointRevised"
                        and r.get("id") == point_dedicated_id]
    assert len(obj_mut) == 1
    assert obj_mut[0]["state"]["quantityMinor"] == 19
    assert len(pt_rev) == 1 and pt_rev[0]["quantityMinor"] == 19
    assert len(pt_dedicated_rev) == 1
    assert pt_dedicated_rev[0]["quantityMinor"] == 19
    for point_key in (point2_id, point_dedicated_id):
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
    assert _components(sdk, "Object", "id", obj2_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point2_id) == (19, 0, "orgs")
    assert _components(sdk, "Point", "id", point_dedicated_id) == (
        19, 0, "orgs")


def test_reading_event_immutable_correction_and_point_reading(q_env):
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


def test_legacy_eventid_only_target_refused_without_writing(q_env):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    ev = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    ev_id = ev["id"]
    proj = sdk._get_proj()
    # Seed a real journal record, then shape ONLY the disposable projection into
    # the pre-#15734 legacy identity (eventId present, id absent).
    with _replay_write_scope():
        proj.apply({"type": "EntityMutated", "id": ev_id, "label": "Event",
                    "op": "revise", "state": {"id": None}})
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

    # `create_entity("event", _server_id=legacy_eventId)` probes BOTH `id` and
    # `eventId`, so the in-place value edit on the legacy reading is refused too.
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
        proj.apply({"type": "EntityMutated", "id": ordinary_id,
                    "label": "Event", "op": "revise", "state": {"id": None}})
    before = len(_journal(journal))
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(ordinary_id, unit=None)
    row = proj.g.ro_query(
        "MATCH (e:Event {eventId:$eid}) RETURN e.quantityMinor, "
        "e.quantityExponent, e.unit", params={"eid": ordinary_id}).result_set[0]
    assert tuple(row) == (15, 0, "orgs")
    assert len(_journal(journal)) == before


def test_event_api_reading_value_refusal_surface(q_env, tmp_path):
    sdk, events, _journal_path = q_env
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

    # A nested malformed quantity is refused wherever it rides in the payload.
    walk_api = EventAPI(EventLog(str(tmp_path / "walk-events.jsonl")),
                        initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        walk_api._emit("EventRecorded", event={"quantityMinor": 10})
    with pytest.raises(QuantityValueError):
        walk_api.emit_belief("EventRecorded",
                             uses=[{"quantityMinor": 10, "unit": "orgs"}])
    assert _journal(tmp_path / "walk-events.jsonl") == []

    # `emit_belief` restored its `**payload`-only signature: a caller's forged
    # `corrects`/`actor` envelope keys now land in `payload` and are refused by
    # `_refuse_caller_named_funnel_keys` (`_ENVELOPE_KEYS_AT_PASSTHROUGH`)
    # instead of binding to the named params before the refusal ran.
    with pytest.raises(ValueError, match="journal ENVELOPE fields"):
        api.emit_belief("SomeBelief", id="x", corrects="evt-forged",
                        actor="someone-else")

    # A `str` subclass whose `__eq__` lies still engages the guards: `_KEq`
    # compares False to a plain `str`, but `_plain_str` grades the base content.
    with pytest.raises(ReadingValueImmutableError):
        api._emit(_KEq("EventRecorded"),
                  {"id": ev_id, "eventKind": "measurement",
                   **quantity_props(19, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief(_KEq("EntityMutated"), id=ev_id, label="Event",
                        op=_KEq("revise"), state={"eventKind": "meeting"})
    # A `_KLieEq` VALUE whose `__eq__` claims "measurement" while its content is
    # "meeting" must still be refused as a reclassification (kills deleting
    # `_plain_content` from `refuse_reading_value_change`).
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(ev_id, eventKind=_KLieEq("meeting"))

    # A SPLIT EventRecorded shape against an EXISTING reading Event: `id` /
    # `eventKind` positionally and the reading-value fields in the kwargs — the
    # spliced guard must see the combined map and refuse the in-place edit.
    split_log = tmp_path / "split-events.jsonl"
    split_api = EventAPI(EventLog(str(split_log)), initiated_by="extractor",
                         projection=sdk._get_proj())
    with pytest.raises(ReadingValueImmutableError):
        split_api._emit("EventRecorded", {"id": ev_id,
                                          "eventKind": "measurement"},
                        **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        split_api._emit("EventRecorded", quantity_props(19, unit="orgs"),
                        id=ev_id, eventKind="measurement")
    with pytest.raises(ReadingValueImmutableError):
        split_api._emit("EventRecorded",
                        {"event": {"id": ev_id, "eventKind": "measurement",
                                   **quantity_props(19, unit="orgs")}})
    # An `OrderedDict` nested `event` (a dict subclass) acquires the lock and is
    # unwrapped the same way `_emit`/`_upsert_event` unwrap it.
    with pytest.raises(ReadingValueImmutableError):
        split_api.emit_belief(
            "EventRecorded",
            event=OrderedDict(id=ev_id, eventKind="measurement",
                              **quantity_props(19, unit="orgs")))
    # A non-exact-`dict` positional `record[0]` (a mapping subclass) is refused.
    with pytest.raises(ValueError, match="record payload must be an exact"):
        split_api._emit("EventRecorded", OrderedDict(id=ev_id))
    assert _journal(split_log) == []
    assert _components(sdk, "Event", "id", ev_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", ev_id)["eventKind"] == "measurement"

    # PointRevised editing a measurement `:Point` reading is refused, through
    # both channels — and a nested `event` DECOY must not redirect the lock:
    # the Point id (not the decoy) is locked and refused.
    point = sdk._create_point("statement", "Reading point",
                              **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(point["id"], eventKind="measurement")
    pt_log = tmp_path / "pt.jsonl"
    pt_api = EventAPI(EventLog(str(pt_log)), initiated_by="extractor",
                      projection=sdk._get_proj())
    with pytest.raises(ReadingValueImmutableError):
        pt_api._emit("PointRevised", {"id": point["id"],
                                      **quantity_props(19, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        pt_api.emit_belief("PointRevised", id=point["id"],
                           event={"id": "decoy"},
                           **quantity_props(19, unit="orgs"))
    with pytest.raises(ReadingValueImmutableError):
        pt_api.emit_belief("EntityMutated", id=point["id"], label="Point",
                           op="revise", state=quantity_props(19, unit="orgs"))
    assert _components(sdk, "Point", "id", point["id"]) == (15, 0, "orgs")
    assert _journal(pt_log) == []

    # PointRevised(unit=None) on a quantity-bearing (non-reading) Point is a
    # one-sided quantity strip and is refused.
    ordinary_pt = sdk._create_point("statement", "Ordinary point",
                                    **quantity_props(42, unit="orgs"))
    with pytest.raises(QuantityValueError):
        pt_api._emit("PointRevised", {"id": ordinary_pt["id"], "unit": None})
    with pytest.raises(QuantityValueError):
        pt_api.emit_belief("PointRevised", id=ordinary_pt["id"], unit=None)
    # `EntityMutated(label="Point", state={"unit": None})`: an ordinary Point
    # is a one-sided quantity strip (`QuantityValueError`); a reading Point is
    # refused as an in-place value edit (`ReadingValueImmutableError`).
    with pytest.raises(QuantityValueError):
        pt_api.emit_belief("EntityMutated", id=ordinary_pt["id"], label="Point",
                           op="revise", state={"unit": None})
    with pytest.raises(ReadingValueImmutableError):
        pt_api.emit_belief("EntityMutated", id=point["id"], label="Point",
                           op="revise", state={"unit": None})
    assert _components(sdk, "Point", "id", ordinary_pt["id"]) == (42, 0, "orgs")
    assert _components(sdk, "Point", "id", point["id"]) == (15, 0, "orgs")
    assert _journal(pt_log) == []

    # A re-emit of the existing measurement Event omitting `eventKind` must not
    # strip `measurement` (which would unlock a later value edit) — proven by a
    # follow-up in-place edit still being refused from the reconstructed state.
    journal_api = EventAPI(EventLog(str(_journal_path)), initiated_by="extractor")
    journal_api._emit("EventRecorded", {"id": ev_id,
                                        "quantityMinor": 15,
                                        "quantityExponent": 0,
                                        "unit": "orgs"})
    with pytest.raises(ReadingValueImmutableError):
        journal_api._emit("EventRecorded", {"id": ev_id,
                                            "eventKind": "measurement",
                                            **quantity_props(19, unit="orgs")})
    assert _node(sdk, "Event", "id", ev_id)["eventKind"] == "measurement"

    # An explicit `eventKind: None` in the journal is the SAME silence as an
    # omitted key: the fold preserves `measurement`, never strips it.
    with _journal_path.open("a") as f:
        f.write(json.dumps({"type": "EventRecorded", "id": ev_id,
                            "eventKind": None, "quantityMinor": 15,
                            "quantityExponent": 0, "unit": "orgs"}) + "\n")
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _node(sdk, "Event", "id", ev_id)["eventKind"] == "measurement"
    assert _components(sdk, "Event", "id", ev_id) == (15, 0, "orgs")

    # Journal-only Event alias tracking: an EventRecorded with distinct id and
    # eventId lets an EntityMutated addressed by either alias reach prior state;
    # a delete resets the tracked alias set.
    alias_log_path = tmp_path / "event-alias.jsonl"
    EventLog(str(alias_log_path)).append({
        "type": "EventRecorded", "id": "ev-alias-id",
        "eventId": "ev-alias-eid", "eventKind": "measurement",
        **quantity_props(15, unit="orgs")})
    alias_api = EventAPI(EventLog(str(alias_log_path)),
                         initiated_by="extractor")
    for _alias in ("ev-alias-id", "ev-alias-eid"):
        with pytest.raises(ReadingValueImmutableError):
            alias_api.emit_belief("EntityMutated", id=_alias, label="Event",
                                  op="revise", state={"unit": None})
    alias_api.emit_belief("EntityMutated", id="ev-alias-id", label="Event",
                          op="delete")
    EventLog(str(alias_log_path)).append({
        "type": "EventRecorded", "id": "ev-alias-2",
        "eventId": "ev-alias-eid", "eventKind": "measurement",
        **quantity_props(19, unit="orgs")})
    alias_api.emit_belief("EntityMutated", id="ev-alias-id", label="Event",
                          op="revise", state={"unit": None})
    EventLog(str(alias_log_path)).append({
        "type": "EventRecorded", "id": "ev-alias-id", "eventId": "ev-alias-id",
        "eventKind": "measurement", **quantity_props(21, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        alias_api.emit_belief("EntityMutated", id="ev-alias-id", label="Event",
                              op="revise", state={"unit": None})


def test_reopened_journal_without_projection_withholds_edits(q_env, tmp_path):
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

    # A `:Point` reading (eventKind="measurement" in its PointAdded) and an
    # ordinary quantity Object/Point are reconstructed from the journal alone.
    pt_reading = sdk._create_point(
        "statement", "Reading point", eventKind="measurement",
        **quantity_props(15, unit="orgs"))
    pt_reading_id = pt_reading["id"]
    ordinary_obj = sdk._create_object("OrdObj", "indicator",
                                      **quantity_props(42, unit="orgs"))
    ordinary_pt = sdk._create_point("statement", "OrdPt",
                                    **quantity_props(42, unit="orgs"))
    before_pt = len(_journal(journal))

    # Reopen without a projection: `PointRevised` / `EntityMutated(label="Point")`
    # on the reading Point refuse from the journal, and a bare `unit=None` strip
    # on the ordinary Point/Object refuses too — zero journal append.
    api = EventAPI(EventLog(str(journal)), initiated_by="extractor")
    with pytest.raises(ReadingValueImmutableError):
        api._emit("PointRevised",
                  {"id": pt_reading_id, **quantity_props(19, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=pt_reading_id, label="Point",
                        op="revise", state=quantity_props(19, unit="orgs"))
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=ordinary_obj["id"], label="Object",
                        op="revise", state={"unit": None})
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=ordinary_pt["id"], label="Point",
                        op="revise", state={"unit": None})
    assert len(_journal(journal)) == before_pt

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", ordinary_pt["id"]) == (42, 0, "orgs")
    assert _components(sdk, "Object", "id", ordinary_obj["id"]) == (42, 0, "orgs")
    assert _components(sdk, "Point", "id", pt_reading_id) == (15, 0, "orgs")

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
    with pytest.raises(ReadingValueImmutableError):
        blind.emit_belief("EntityMutated", id="ev_blind", label="Event",
                          op="revise", state={"eventKind": "meeting"})
    # Fail-closed on `:Point` / `:Object` too (no silent journal-less bypass).
    with pytest.raises(ReadingValueImmutableError):
        blind.emit_belief("EntityMutated", id="pt_blind", label="Point",
                          op="revise", state={"unit": None})
    with pytest.raises(ReadingValueImmutableError):
        blind.emit_belief("EntityMutated", id="obj_blind", label="Object",
                          op="revise", state={"unit": None})
    with pytest.raises(ReadingValueImmutableError):
        blind._emit("PointRevised",
                    {"id": "pt_blind", **quantity_props(19, unit="orgs")})
    assert blind.log.records == []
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

    # Behavioral: a label-LESS delete (fields under the nested `point` dict, the
    # `_norm` splice shape) clears the prior reading state id-wide, so a later
    # reading edit is ADMITTED (nothing left to protect).
    del_log = tmp_path / "del1.jsonl"
    del_api = EventAPI(EventLog(str(del_log)), initiated_by="extractor")
    del_api.add_event("ev", "measurement", **quantity_props(15, unit="orgs"))
    EventLog(str(del_log)).append(
        {"type": "EntityMutated", "id": "ev", "point": {"op": "delete"}})
    del_reopened = EventAPI(EventLog(str(del_log)), initiated_by="extractor")
    del_reopened.add_event("ev", "measurement", **quantity_props(19, unit="orgs"))
    assert len(_journal(del_log)) == 3

    # Behavioral: a CANONICAL non-Event delete (`label="Object"`) deletes only
    # that kind — the `:Event` is untouched, so the prior reading state survives
    # and a reading edit is still REFUSED.
    del2_log = tmp_path / "del2.jsonl"
    del2_api = EventAPI(EventLog(str(del2_log)), initiated_by="extractor")
    del2_api.add_event("ev", "measurement", **quantity_props(15, unit="orgs"))
    EventLog(str(del2_log)).append(
        {"type": "EntityMutated", "id": "ev", "label": "Object",
         "op": "delete"})
    del2_reopened = EventAPI(EventLog(str(del2_log)), initiated_by="extractor")
    with pytest.raises(ReadingValueImmutableError):
        del2_reopened.add_event("ev", "measurement",
                                **quantity_props(19, unit="orgs"))
    assert len(_journal(del2_log)) == 2


def test_delayed_writer_race_and_lock_span(q_env, tmp_path):
    sdk, events, journal = q_env
    proj = sdk._get_proj()
    # Two REAL threads race a fresh-Event create on the SAME deterministic id
    # (15 vs 19). The per-id lock must SERIALIZE the read→write window: Thread 1
    # commits 15, then Thread 2 reads the committed 15 and raises
    # ReadingValueImmutableError — it must never interleave its guard read
    # before Thread 1's commit. Interpose at `proj.g.ro_query` so Thread 1
    # pauses AFTER its guard read but BEFORE `proj.apply`; then assert Thread 2
    # BLOCKS (it never reaches `ro_query`) until Thread 1 commits.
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

    patcher = mock.patch.object(type(proj.g), "ro_query", _ro_query)
    patcher.start()
    results = {}
    t1 = t2 = None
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
        # bounded ~0.15s: thread 2 must still be blocked on the per-id lock.
        time.sleep(0.15)
        assert guard_calls["n"] == 1, (
            "Thread 2 must block on reading_event_lock_for, not reach ro_query")
        release.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
    finally:
        release.set()
        patcher.stop()
        if t1 is not None:
            t1.join(timeout=10)
        if t2 is not None:
            t2.join(timeout=10)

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

    # The lock ALSO spans `proj.apply` → `_emit_event("EventRecorded", ...)`:
    # pause Thread 1 INSIDE `_emit_event` (after `proj.apply`) and assert Thread
    # 2 blocks OUTSIDE `ro_query` until Thread 1 completes the emit — the lock
    # must not be released at the foot of `proj.apply`.
    span_id = "race-span-1"
    entered_emit = threading.Event()
    release_emit = threading.Event()
    real_emit_event = sdk._emit_event
    span_guard_calls = {"n": 0}

    def _count_guard_ro_query(self, *args, **kwargs):
        cypher = args[0] if args else kwargs.get("cypher", "")
        if cypher.startswith("MATCH (n:Event {id:$id})"):
            span_guard_calls["n"] += 1
        return real_ro_query(self, *args, **kwargs)

    def _paused_emit(self, *args, **kwargs):
        # Patched as an INSTANCE attribute, so `self` here is the first
        # positional argument (`"EventRecorded"`), NOT the SDK — forward it
        # as the bound method's `type_`.
        entered_emit.set()
        release_emit.wait(timeout=10)
        return real_emit_event(self, *args, **kwargs)

    span_patcher = mock.patch.object(type(proj.g), "ro_query",
                                     _count_guard_ro_query)
    span_patcher.start()
    span_results = {}
    emit_patcher = mock.patch.object(sdk, "_emit_event", _paused_emit)
    emit_patcher.start()
    s1 = s2 = None
    try:
        def _span_15():
            sdk.create_entity("event", "span reading", _server_id=span_id,
                              eventKind="measurement",
                              **quantity_props(15, unit="orgs"))

        def _span_19():
            try:
                sdk.create_entity("event", "span reading", _server_id=span_id,
                                  eventKind="measurement",
                                  **quantity_props(19, unit="orgs"))
            except ReadingValueImmutableError:
                span_results["edit"] = "refused"
            else:
                span_results["edit"] = "admitted"

        s1 = threading.Thread(target=_span_15)
        s1.start()
        assert entered_emit.wait(timeout=10), (
            "Thread 1 never reached _emit_event (after proj.apply)")
        s2 = threading.Thread(target=_span_19)
        s2.start()
        # bounded ~0.15s: thread 2 must still be blocked on the spanning lock.
        time.sleep(0.15)
        assert span_guard_calls["n"] == 1, (
            "Thread 2 must block on the lock spanning _emit_event, not reach "
            "ro_query while Thread 1 holds the emit open")
        release_emit.set()
        s1.join(timeout=10)
        s2.join(timeout=10)
    finally:
        release_emit.set()
        emit_patcher.stop()
        span_patcher.stop()
        if s1 is not None:
            s1.join(timeout=10)
        if s2 is not None:
            s2.join(timeout=10)

    assert not s1.is_alive() and not s2.is_alive()
    assert span_results["edit"] == "refused", (
        "the span writer must not rewrite the reading's value in place")
    assert _components(sdk, "Event", "id", span_id) == (15, 0, "orgs")
    assert _node(sdk, "Event", "id", span_id)["eventKind"] == "measurement"

    # Cross-door mutual exclusion: the SAME per-id lock serializes an SDK door
    # and an EventAPI door. Pause an SDK Event create inside `_emit_event`, then
    # EventAPI `emit_belief` (EntityMutated, PointRevised and a nested
    # OrderedDict EventRecorded) on the SAME id blocks before its guard read.
    xdoor_id = "race-xdoor-1"
    xdoor_api = EventAPI(EventLog(str(tmp_path / "xdoor.jsonl")),
                         initiated_by="extractor", projection=sdk._get_proj())
    xdoor_entered = threading.Event()
    xdoor_release = threading.Event()
    xdoor_api_guards = {"n": 0}

    def _count_xdoor_guards(self, *args, **kwargs):
        cypher = args[0] if args else kwargs.get("cypher", "")
        if (cypher.startswith("MATCH (e:Event) WHERE e.id")
                or cypher.startswith("MATCH (p:Point) WHERE p.id")):
            xdoor_api_guards["n"] += 1
        return real_ro_query(self, *args, **kwargs)

    def _paused_xdoor_emit(self, *args, **kwargs):
        xdoor_entered.set()
        xdoor_release.wait(timeout=10)
        return real_emit_event(self, *args, **kwargs)

    xdoor_ro_patcher = mock.patch.object(type(proj.g), "ro_query",
                                         _count_xdoor_guards)
    xdoor_ro_patcher.start()
    xdoor_emit_patcher = mock.patch.object(sdk, "_emit_event",
                                           _paused_xdoor_emit)
    xdoor_emit_patcher.start()
    xdoor_results = {}
    x1 = x2 = None
    try:
        def _xdoor_sdk():
            sdk.create_entity("event", "xdoor", _server_id=xdoor_id,
                              eventKind="measurement",
                              **quantity_props(15, unit="orgs"))

        def _xdoor_api():
            try:
                xdoor_api.emit_belief(
                    "EntityMutated", id=xdoor_id, label="Event", op="revise",
                    state=quantity_props(19, unit="orgs"))
            except ReadingValueImmutableError:
                xdoor_results["edit"] = "refused"
            else:
                xdoor_results["edit"] = "admitted"

        x1 = threading.Thread(target=_xdoor_sdk)
        x1.start()
        assert xdoor_entered.wait(timeout=10), (
            "SDK create never reached _emit_event")
        x2 = threading.Thread(target=_xdoor_api)
        x2.start()
        time.sleep(0.15)
        assert xdoor_api_guards["n"] == 0, (
            "EventAPI must block on the shared per-id lock, not reach its "
            "reading guard read")
        xdoor_release.set()
        x1.join(timeout=10)
        x2.join(timeout=10)
    finally:
        xdoor_release.set()
        xdoor_emit_patcher.stop()
        xdoor_ro_patcher.stop()
        if x1 is not None:
            x1.join(timeout=10)
        if x2 is not None:
            x2.join(timeout=10)

    assert not x1.is_alive() and not x2.is_alive()
    assert xdoor_results["edit"] == "refused", (
        "the EventAPI writer must refuse once the SDK write commits the reading")
    assert _components(sdk, "Event", "id", xdoor_id) == (15, 0, "orgs")
    assert _journal(tmp_path / "xdoor.jsonl") == []

    # Nested OrderedDict EventRecorded cross-door: the SAME per-id lock spans an
    # SDK Event create and an EventAPI `emit_belief("EventRecorded",
    # event=OrderedDict(id=..., ...))` on the SAME id.
    ord_id = "race-xdoor-ord-1"
    ord_api = EventAPI(EventLog(str(tmp_path / "xdoor-ord.jsonl")),
                       initiated_by="extractor", projection=sdk._get_proj())
    ord_entered = threading.Event()
    ord_release = threading.Event()
    ord_guards = {"n": 0}

    def _count_ord_guards(self, *args, **kwargs):
        cypher = args[0] if args else kwargs.get("cypher", "")
        if cypher.startswith("MATCH (e:Event) WHERE e.id"):
            ord_guards["n"] += 1
        return real_ro_query(self, *args, **kwargs)

    def _paused_ord_emit(self, *args, **kwargs):
        ord_entered.set()
        ord_release.wait(timeout=10)
        return real_emit_event(self, *args, **kwargs)

    ord_ro_patcher = mock.patch.object(type(proj.g), "ro_query", _count_ord_guards)
    ord_ro_patcher.start()
    ord_emit_patcher = mock.patch.object(sdk, "_emit_event", _paused_ord_emit)
    ord_emit_patcher.start()
    ord_results = {}
    o1 = o2 = None
    try:
        def _ord_sdk():
            sdk.create_entity("event", "ord", _server_id=ord_id,
                              eventKind="measurement",
                              **quantity_props(15, unit="orgs"))

        def _ord_api():
            try:
                ord_api.emit_belief(
                    "EventRecorded",
                    event=OrderedDict(id=ord_id, eventKind="measurement",
                                      **quantity_props(19, unit="orgs")))
            except ReadingValueImmutableError:
                ord_results["edit"] = "refused"
            else:
                ord_results["edit"] = "admitted"

        o1 = threading.Thread(target=_ord_sdk)
        o1.start()
        assert ord_entered.wait(timeout=10), (
            "SDK create never reached _emit_event")
        o2 = threading.Thread(target=_ord_api)
        o2.start()
        time.sleep(0.15)
        assert ord_guards["n"] == 0, (
            "EventAPI EventRecorded must block on the shared per-id lock, not "
            "reach its reading guard read")
        ord_release.set()
        o1.join(timeout=10)
        o2.join(timeout=10)
    finally:
        ord_release.set()
        ord_emit_patcher.stop()
        ord_ro_patcher.stop()
        if o1 is not None:
            o1.join(timeout=10)
        if o2 is not None:
            o2.join(timeout=10)

    assert not o1.is_alive() and not o2.is_alive()
    assert ord_results["edit"] == "refused", (
        "the EventRecorded writer must refuse once the SDK write commits")
    assert _components(sdk, "Event", "id", ord_id) == (15, 0, "orgs")
    assert _journal(tmp_path / "xdoor-ord.jsonl") == []

    # PointRevised cross-door: pause an SDK `_update_point` inside `_emit_event`
    # and an EventAPI `emit_belief("PointRevised", id=pid, ...)` on the SAME id
    # blocks before its `:Point` guard read (`MATCH (p:Point) WHERE p.id`).
    pt_reading = sdk._create_point("statement", "xdoor reading point",
                                   **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(pt_reading["id"], eventKind="measurement")
    pt_api = EventAPI(EventLog(str(tmp_path / "xdoor-pt.jsonl")),
                      initiated_by="extractor", projection=sdk._get_proj())
    pt_entered = threading.Event()
    pt_release = threading.Event()
    pt_guards = {"n": 0}

    def _count_pt_guards(self, *args, **kwargs):
        cypher = args[0] if args else kwargs.get("cypher", "")
        if cypher.startswith("MATCH (p:Point) WHERE p.id"):
            pt_guards["n"] += 1
        return real_ro_query(self, *args, **kwargs)

    def _paused_pt_emit(self, *args, **kwargs):
        pt_entered.set()
        pt_release.wait(timeout=10)
        return real_emit_event(self, *args, **kwargs)

    pt_ro_patcher = mock.patch.object(type(proj.g), "ro_query", _count_pt_guards)
    pt_ro_patcher.start()
    pt_emit_patcher = mock.patch.object(sdk, "_emit_event", _paused_pt_emit)
    pt_emit_patcher.start()
    pt_results = {}
    p1 = p2 = None
    try:
        def _xdoor_pt_sdk():
            sdk._update_point(pt_reading["id"], content="xdoor revised")

        def _xdoor_pt_api():
            try:
                pt_api.emit_belief("PointRevised", id=pt_reading["id"],
                                   **quantity_props(25, unit="orgs"))
            except ReadingValueImmutableError:
                pt_results["edit"] = "refused"
            else:
                pt_results["edit"] = "admitted"

        p1 = threading.Thread(target=_xdoor_pt_sdk)
        p1.start()
        assert pt_entered.wait(timeout=10), (
            "SDK _update_point never reached _emit_event")
        p2 = threading.Thread(target=_xdoor_pt_api)
        p2.start()
        time.sleep(0.15)
        assert pt_guards["n"] == 0, (
            "EventAPI PointRevised must block on the shared per-id lock, not "
            "reach its :Point reading guard read")
        pt_release.set()
        p1.join(timeout=10)
        p2.join(timeout=10)
    finally:
        pt_release.set()
        pt_emit_patcher.stop()
        pt_ro_patcher.stop()
        if p1 is not None:
            p1.join(timeout=10)
        if p2 is not None:
            p2.join(timeout=10)

    assert not p1.is_alive() and not p2.is_alive()
    assert pt_results["edit"] == "refused", (
        "the PointRevised writer must refuse once the SDK write commits")
    assert _journal(tmp_path / "xdoor-pt.jsonl") == []


def test_value_evidence_clash_and_decode_edges(q_env):
    sdk, _events, _journal = q_env
    # A carrier holding a money value whose evidence is then overwritten by a
    # percent value's `verbatim` is refused at update time (shared evidence).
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
    with pytest.raises(PercentValueError):
        sdk._update_point(q_point["id"],
                          **money_props(1900, "USD", minor_unit_exponent=2,
                                        verbatim="$19"))
    with pytest.raises(PercentValueError):
        sdk._update_point(q_point["id"],
                          **percent_props(1200, verbatim="12%"))
    assert _components(sdk, "Point", "id", q_point["id"]) == (15, 0, "orgs")

    # A stored MONEY updated with a quantity `verbatim` is refused too.
    m_point = sdk._create_point(
        "statement", "Money point 2",
        **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"))
    with pytest.raises(PercentValueError):
        sdk._update_point(m_point["id"],
                          **quantity_props(15, unit="orgs", verbatim="15 orgs"))
    node = _node(sdk, "Point", "id", m_point["id"])
    assert node.get("verbatim") == "$19"

    # The ambiguous duplicate-rendered-key evidence shape is refused FIRST —
    # before the `verbatim` early return — at the shared-evidence seam too.
    with pytest.raises(ValueError, match="more than one key"):
        sdk._update_point(q_point["id"],
                          **{_KHash("verbatim"): None, "verbatim": "$19"})
    with pytest.raises(ValueError, match="more than one key"):
        sdk.update_knowledge(q_point["id"],
                             **{_KHash("verbatim"): None, "verbatim": "$19"})
    assert _components(sdk, "Point", "id", q_point["id"]) == (15, 0, "orgs")

    # latest_readings decodes a scaled quantity.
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

    # _decode_reading_row edge cases ride the PUBLIC `latest_readings` surface:
    # store each Cypher-storable shape directly on the graph (the SDK refuses
    # the malformed ones at write time) and decode through `latest_readings`.
    # Only `basisPoints=10 ** 400` (which Cypher cannot store) stays a direct
    # `_decode_reading_row` call.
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

    def _public_decode(**over):
        ev = sdk._create_event(
            "decode reading", "measurement", aboutObject=indicator["id"],
            startedAt="2026-12-12T00:00:00Z",
            **quantity_props(1, unit="orgs"))
        with _replay_write_scope():
            sdk._get_proj().apply({
                "type": "EntityMutated", "id": ev["id"], "label": "Event",
                "op": "revise", "state": over,
            })
        for r in latest_readings(sdk, indicator["id"]):
            if r.reading_id == ev["id"]:
                return r.value, r.unit
        return None, None

    # a quantity exponent outside 0..9 is refused (no half-quantity).
    assert _public_decode(quantityExponent=10)[0] is None

    # a quantity with no unit is refused.
    assert _public_decode(unit=None)[0] is None

    # a non-int (float) exponent decodes to None rather than truncating.
    assert _public_decode(quantityExponent=1.5)[0] is None

    # a huge negative exponent underflows to ZeroDivisionError → None.
    assert _public_decode(quantityExponent=-1000)[0] is None

    # a NEGATIVE in-range exponent is still out of the 0..9 bound → None.
    assert _public_decode(quantityExponent=-1)[0] is None

    # an EMPTY unit is a half-quantity → None.
    assert _public_decode(unit="")[0] is None

    # a NON-STR unit is a half-quantity → None.
    assert _public_decode(unit=123)[0] is None

    # a basisPoints so large `float()` raises OverflowError → None (never a
    # crash on the row walk).
    assert _decode_reading_row(row(basisPoints=10 ** 400))[0] is None

    # scalar value still wins over any structural field.
    assert _public_decode(value=7, unit="minutes") == (7.0, "minutes")

    # …even when every structural column is ALSO populated (precedence holds
    # over a well-formed money/percent/quantity set).
    assert _public_decode(
        value=7, unit="minutes", amountMinor=1900, minorUnitExponent=2,
        currency="USD", basisPoints=1200, quantityMinor=42,
        quantityExponent=2) == (7.0, "minutes")


def test_str_subclass_smuggling_dedup_and_bind_partial(q_env, tmp_path):
    sdk, events, _jp = q_env
    # A str-subclass key (content names the quantity field, hash lies) is filed
    # under the guarded name by the writer but missed by hash membership — the
    # renderer-union view must still grade it as a malformed quantity.
    with pytest.raises(QuantityValueError):
        sdk._create_object("Broken", "indicator",
                           **{_KHash("quantityMinor"): 10})
    # The MONEY shape is hardened the same way.
    with pytest.raises(ValueError, match="money value refused"):
        sdk._create_object("BrokenMoney", "indicator",
                           **{_KHash("amountMinor"): 1900})
    # The PERCENT shape too, on the object door AND the `_skip_sanitize` Source
    # seam.
    with pytest.raises(PercentValueError):
        sdk._create_object("BrokenPercent", "indicator",
                           **{_KHash("basisPoints"): 20000})
    with pytest.raises(PercentValueError):
        sdk._create_source("https://x.example/pct", "document",
                           **{_KHash("basisPoints"): 20000})
    # A duplicate-rendered-key write has an unknowable landing value → refused.
    with pytest.raises(ValueError, match="more than one key"):
        sdk._create_object("Broken2", "indicator", quantityMinor=10,
                           quantityExponent=0, unit="orgs",
                           **{_KHash("quantityMinor"): 12})
    # A str-subclass quantity key on the UPDATE door survives rebuild.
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
    with pytest.raises(ValueError, match="not an exact"):
        api._emit("EventRecorded", {_KHash("quantityMinor"): 10})
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event",
                        op=_KHash("revise"), state={"eventKind": "meeting"})
    with pytest.raises(ReadingValueImmutableError):
        api._emit(_KHash("EventRecorded"),
                  {"id": ev_id, "eventKind": "measurement",
                   **quantity_props(19, unit="orgs")})
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded", {"id": "", "eventId": ev_id,
                                    "eventKind": "measurement",
                                    **quantity_props(19, unit="orgs")})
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

    # create_point(dedup=True): a str-subclass-keyed `None` money/quantity field
    # is DROPPED (via the renderer union), never forwarded to `update_point`'s
    # `SET n += $props` where `None` would DELETE the stored field — the retry
    # neither raises nor deletes. The ambiguous duplicate-rendered-key shape is
    # refused before the drop.
    dedup_point = sdk._create_point(
        "statement", "Dedup point",
        **quantity_props(15, unit="orgs", verbatim="15 orgs"))
    dedup_pid = dedup_point["id"]
    sdk._create_point("statement", "Dedup point", dedup=True,
                      **{_KHash("verbatim"): None})
    assert _node(sdk, "Point", "id", dedup_pid).get("verbatim") == "15 orgs"
    assert _components(sdk, "Point", "id", dedup_pid) == (15, 0, "orgs")
    sdk._create_point("statement", "Dedup point", dedup=True,
                      **{_KHash("unit"): None})
    assert _components(sdk, "Point", "id", dedup_pid) == (15, 0, "orgs")
    with pytest.raises(ValueError, match="more than one key"):
        sdk._create_point("statement", "Dedup point", dedup=True,
                          **{_KHash("verbatim"): None, "verbatim": "15 orgs"})
    assert _node(sdk, "Point", "id", dedup_pid).get("verbatim") == "15 orgs"

    # bind_partial routing: a keyword `id=` (not positional) still resolves the
    # reading lock; a non-`str` id reaches the door's own NAMED refusal — never
    # an `unhashable` TypeError, never a silent no-op — with VALID quantity
    # props so the quantity gate is not the thing that fires.
    reading_point = sdk._create_point("statement", "Reading point kw",
                                      **quantity_props(15, unit="orgs"))
    sdk.update_knowledge(reading_point["id"], eventKind="measurement")
    with pytest.raises(ReadingValueImmutableError):
        sdk._update_point(id=reading_point["id"], quantityMinor=19)
    _valid_qty = quantity_props(19, unit="orgs")
    with pytest.raises(ValueError, match="id must be a str"):
        sdk._update_point(["bad"], **_valid_qty)
    with pytest.raises(ValueError, match="id must be a str"):
        sdk._update_point(id=["bad"], **_valid_qty)
    with pytest.raises(ValueError, match="id must be a str"):
        sdk.update_knowledge(["bad"], **_valid_qty)
    with pytest.raises(ValueError, match="id must be a str"):
        sdk.update_knowledge(id=["bad"], **_valid_qty)
    with pytest.raises(ValueError, match="id must be a str"):
        sdk._update_entity(id_val=["bad"], **_valid_qty)
    with pytest.raises(ValueError, match="_server_id must be a str"):
        sdk.create_entity("event", "bad id", _server_id=["bad"],
                          eventKind="measurement", **_valid_qty)
    with pytest.raises(ValueError, match="must be a str"):
        api.emit_belief("EntityMutated", id=["bad"], label="Event",
                        op="revise", state=dict(_valid_qty))
    with pytest.raises(ValueError, match="must be a str"):
        api._emit("EntityMutated",
                  {"id": ["bad"], "label": "Event", "op": "revise",
                   "state": dict(_valid_qty)})
    with pytest.raises(ValueError, match="must be a str"):
        api.emit_belief("EventRecorded",
                        event=OrderedDict(id=["bad"], eventKind="measurement",
                                          **dict(_valid_qty)))


def test_source_non_event_quantity_and_rebuild_parity(q_env, tmp_path):
    sdk, events, journal = q_env
    # A malformed quantity (mantissa with no unit) is refused at the
    # `_skip_sanitize` Source seam.
    with pytest.raises(QuantityValueError):
        sdk._create_source("https://x.example/a", "document",
                           quantityMinor=10)
    # One `verbatim` beside two value shapes is refused there too.
    with pytest.raises(PercentValueError):
        sdk._create_source(
            "https://x.example/b", "document",
            **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"),
            **quantity_props(1, unit="orgs"))

    # A bare `unit=None` state op on a non-Event quantity-bearing node strips
    # one third of the value and is refused at the Event API seam.
    obj = sdk._create_object("Tranche", "indicator",
                             **quantity_props(42, unit="orgs"))
    api_log = tmp_path / "api-events.jsonl"
    api = EventAPI(EventLog(str(api_log)), initiated_by="extractor",
                   projection=sdk._get_proj())
    with pytest.raises(QuantityValueError):
        api.emit_belief("EntityMutated", id=obj["id"], label="Object",
                        op="revise", state={"unit": None})
    with pytest.raises(QuantityValueError):
        api._emit("EntityMutated", {"id": obj["id"], "label": "Object",
                                    "op": "revise", "state": {"unit": None}})
    assert _components(sdk, "Object", "id", obj["id"]) == (42, 0, "orgs")
    assert _journal(api_log) == []

    # degrade_read fails CLOSED: a transient graph read failure under
    # `degrade_read` must withhold the edit, not return None and admit.
    indicator = sdk._create_object("Paying orgs", "indicator")
    old = _reading(sdk, indicator["id"], 15, at="2026-12-12T00:00:00Z")
    old_id = old["id"]
    degrade_log = tmp_path / "degrade-events.jsonl"
    degrade_api = EventAPI(EventLog(str(degrade_log)), initiated_by="extractor",
                           projection=sdk._get_proj())

    class _Boom:
        def ro_query(self, *a, **k):
            raise OSError("transient graph read failure")

    real_g = sdk._get_proj().g
    try:
        sdk._get_proj().g = _Boom()
        with pytest.raises(ReadingValueImmutableError):
            degrade_api.emit_belief("EntityMutated", id=old_id, label="Event",
                                    op="revise",
                                    state=quantity_props(19, unit="orgs"))
    finally:
        sdk._get_proj().g = real_g
    assert _components(sdk, "Event", "id", old_id) == (15, 0, "orgs")

    # rebuild_all parity: a later same-file PointAdded re-emit that OMITS
    # `verbatim` must not suppress the earlier PointRevised's `verbatim` — the
    # per-property quantity anchor suppresses only the fields the re-emit
    # actually wrote. `25` (not `19`) so the re-emit is visibly a DIFFERENT
    # quantity write, not a byte-repeat of the revise.
    point = sdk._create_point("statement", "Quantity point",
                              **quantity_props(15, unit="orgs"))
    pid = point["id"]
    sdk._update_point(pid, **quantity_props(19, unit="orgs",
                                            verbatim="19 orgs"))
    assert _components(sdk, "Point", "id", pid) == (19, 0, "orgs")
    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"

    reemit = {"type": "PointAdded", "point": {
        "id": pid, "content": "Quantity point",
        "quantityMinor": 25, "quantityExponent": 0, "unit": "orgs",
        "status": "live"}}
    with _replay_write_scope():
        sdk._get_proj().apply(reemit)
    with journal.open("a") as f:
        f.write(json.dumps(reemit) + "\n")

    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"
    assert _components(sdk, "Point", "id", pid) == (25, 0, "orgs")
    folded_reemit = fold(_journal(journal))[pid]
    assert folded_reemit.get("verbatim") == "19 orgs"
    assert folded_reemit.get("quantityMinor") == 25
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", pid) == (25, 0, "orgs")
    assert _node(sdk, "Point", "id", pid).get("verbatim") == "19 orgs"

    # A hard delete → recreate tail: id-wide delete, then a recreate carrying
    # NO quantity fields — neither the evidence nor the quantity resurrects.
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

    # Multi-Source journal isolation: src_b is unquantified and created first,
    # so a one-sided strip on src_b must not inherit src_a's quantity.
    src_b = sdk._create_source("https://x.example/iso-b", "document")
    src_a = sdk._create_source("https://x.example/iso-a", "document",
                               **quantity_props(42, unit="orgs"))
    iso_api = EventAPI(EventLog(str(journal)), initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        iso_api.emit_belief("EntityMutated", id=src_a["url"], label="Source",
                            op="revise", state={"unit": None})
    iso_api.emit_belief("EntityMutated", id=src_b["url"], label="Source",
                        op="revise", state={"unit": None})

    # Projection-backed EventAPI with a log lacking read_all: the Source probe
    # must match the graph row by id/url/canonicalUrl, not fall back to a
    # journal. Both the raw url and a tracking-URL canonical alias match.
    class _NoReadAllLog:
        durable = True

        def __init__(self):
            self.records = []

        def append(self, rec):
            self.records.append(rec)
            return len(self.records)

    with _live_write_scope("test-source-quantity"):
        sdk._get_proj().g.query(
            "MATCH (s:Source {url:$u}) "
            "SET s.quantityMinor=42, s.quantityExponent=0, s.unit='orgs'",
            params={"u": src_a["url"]})
    no_read_all_log = _NoReadAllLog()
    src_graph_api = EventAPI(no_read_all_log, initiated_by="extractor",
                             projection=sdk._get_proj())
    for _q in (src_a["url"], src_a["url"] + "?utm_source=9"):
        with pytest.raises(QuantityValueError):
            src_graph_api.emit_belief("EntityMutated", id=_q,
                                      label="Source", op="revise",
                                      state={"unit": None})
    assert no_read_all_log.records == []

    # SourceCreated(id) -> SourceVersioned(id, url) links id↔url/canon: a
    # url-, canon-, or tracking-url-keyed one-sided strip grades the quantity.
    from tortoise.source_identity import normalize_source_url

    partial_log = tmp_path / "partial-source.jsonl"
    partial_url = "https://x.example/partial"
    partial_canon = normalize_source_url(partial_url)
    partial_sid = "src-partial-iso"
    plog = EventLog(str(partial_log))
    plog.append({"type": "SourceCreated", "id": partial_sid,
                 "content": "partial", **quantity_props(25, unit="orgs")})
    plog.append({"type": "SourceVersioned", "id": partial_sid,
                 "url": partial_url})
    partial_api = EventAPI(EventLog(str(partial_log)),
                           initiated_by="extractor")
    for _q in (partial_url, partial_url + "?utm_source=1", partial_canon,
               partial_sid):
        with pytest.raises(QuantityValueError):
            partial_api.emit_belief("EntityMutated", id=_q, label="Source",
                                    op="revise", state={"unit": None})

    # EntityMutated(Source, revise) addressed by a tracking URL / canon still
    # matches the Source slot, and a URL rename binds the new url + canon.
    revise_log = tmp_path / "source-revise.jsonl"
    revise_url = "https://x.example/revise"
    revise_utm = revise_url + "?utm_source=1"
    revise_new = "https://x.example/revised-new"
    rlog = EventLog(str(revise_log))
    rlog.append({"type": "SourceCreated", "id": "src-revise",
                 "url": revise_url, **quantity_props(25, unit="orgs")})
    revise_api = EventAPI(EventLog(str(revise_log)),
                          initiated_by="extractor")
    for _q in (revise_utm, normalize_source_url(revise_url)):
        with pytest.raises(QuantityValueError):
            revise_api.emit_belief("EntityMutated", id=_q, label="Source",
                                   op="revise", state={"unit": None})
    revise_api.emit_belief("EntityMutated", id=revise_utm, label="Source",
                           op="revise", state={"url": revise_new})
    # The rename evicts the old aliases: a one-sided strip addressed by the
    # old url / canon / a tracking variant no longer grades the renamed source.
    for _old in (revise_url, revise_utm, revise_url + "?utm_source=2"):
        revise_api.emit_belief("EntityMutated", id=_old, label="Source",
                               op="revise", state={"unit": None})
    with pytest.raises(QuantityValueError):
        revise_api.emit_belief("EntityMutated", id=revise_new,
                               label="Source", op="revise",
                               state={"unit": None})
    with pytest.raises(QuantityValueError):
        revise_api.emit_belief("EntityMutated", id="src-revise",
                               label="Source", op="revise",
                               state={"unit": None})
    from tortoise.api import _journal_entity_value_state
    id_state = _journal_entity_value_state(
        EventLog(str(revise_log)), "src-revise", "Source")
    assert id_state is not None and id_state["quantityMinor"] == 25
    EventLog(str(revise_log)).append({
        "type": "SourceCreated", "id": "src-reused-b", "url": revise_url,
        **quantity_props(11, unit="orgs")})
    reused_state = _journal_entity_value_state(
        EventLog(str(revise_log)), revise_utm, "Source")
    assert reused_state is not None and reused_state["quantityMinor"] == 11
    renamed_state = _journal_entity_value_state(
        EventLog(str(revise_log)), revise_new, "Source")
    assert renamed_state is not None and renamed_state["quantityMinor"] == 25

    # Shared-id label isolation in the journal: SubjectAdded's quantity must not
    # leak onto ObjectRegistered, so Object is accepted while Subject refuses.
    shared_lbl_log = tmp_path / "shared-label.jsonl"
    shared_lbl = EventLog(str(shared_lbl_log))
    shared_lbl_id = "shared-subject-object"
    shared_lbl.append({"type": "SubjectAdded", "id": shared_lbl_id,
                       "name": "subj", **quantity_props(15, unit="orgs")})
    shared_lbl.append({"type": "ObjectRegistered", "id": shared_lbl_id,
                       "name": "obj"})
    shared_lbl_api = EventAPI(EventLog(str(shared_lbl_log)),
                              initiated_by="extractor")
    shared_lbl_api.emit_belief("EntityMutated", id=shared_lbl_id,
                               label="Object", op="revise",
                               state={"unit": None})
    with pytest.raises(QuantityValueError):
        shared_lbl_api.emit_belief("EntityMutated", id=shared_lbl_id,
                                   label="Subject", op="revise",
                                   state={"unit": None})


def test_cache_fold_denial_value_guards_and_truth_store_fallback(q_env, tmp_path):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    observation_time = "2026-12-12T00:00:00Z"
    qp = quantity_props(19, unit="orgs")

    def _count0(label, key, value):
        return _node_count(sdk, label, key, value) == 0

    # A reading Event created under CacheFoldDenial lands in the truth store
    # (the journal), NOT the derived graph — then every subsequent value edit,
    # reclass and EventAPI write is refused from the truth-store fallback.
    _publish_cache_fold_denial()
    ev = _reading(sdk, indicator["id"], 15, at=observation_time)
    ev_id = ev["id"]
    assert _count0("Event", "id", ev_id)
    assert [r for r in _journal(journal)
            if r.get("type") == "EventRecorded" and r.get("id") == ev_id]

    before = len(_journal(journal))
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(ev_id, **qp)
    with pytest.raises(ReadingValueImmutableError):
        sdk.update_knowledge(ev_id, eventKind="meeting")
    with pytest.raises(ReadingValueImmutableError):
        sdk.create_entity("event", "correction", _server_id=ev_id,
                          eventKind="measurement", **qp)
    assert len(_journal(journal)) == before

    api = EventAPI(EventLog(str(journal)), initiated_by="extractor",
                   projection=sdk._get_proj())
    with pytest.raises(ReadingValueImmutableError):
        api.emit_belief("EntityMutated", id=ev_id, label="Event", op="revise",
                        state=dict(qp))
    with pytest.raises(ReadingValueImmutableError):
        api._emit("EventRecorded",
                  {"id": ev_id, "eventKind": "measurement", **qp})
    assert len(_journal(journal)) == before

    # Concurrent: TWO writers genuinely contend on `_entity_write_lock` for a
    # FRESH id under active `_ce_cache_denial`. The winner pauses inside
    # `_emit_event` (still holding the lock); the loser blocks on the lock, then
    # refuses the winner's committed reading. FalkorDB stays empty (denial) and
    # the journal holds exactly ONE immutable EventRecorded (15, never 19).
    race_id = "cf-race-1"
    race_entered = threading.Event()
    race_release = threading.Event()
    real_emit_event = sdk._emit_event

    def _paused_race_emit(self, *args, **kwargs):
        race_entered.set()
        race_release.wait(timeout=10)
        return real_emit_event(self, *args, **kwargs)

    emit_patcher = mock.patch.object(sdk, "_emit_event", _paused_race_emit)
    emit_patcher.start()
    refusals: list[int] = []

    def _race_create(minor):
        _publish_cache_fold_denial()
        try:
            sdk.create_entity("event", "race", _server_id=race_id,
                              eventKind="measurement",
                              **quantity_props(minor, unit="orgs"))
        except ReadingValueImmutableError:
            refusals.append(1)

    r1 = threading.Thread(target=_race_create, args=(15,))
    r2 = threading.Thread(target=_race_create, args=(19,))
    try:
        r1.start()
        assert race_entered.wait(timeout=10), (
            "the winning writer never reached _emit_event")
        r2.start()
        time.sleep(0.15)
        race_release.set()
        r1.join(timeout=10)
        r2.join(timeout=10)
    finally:
        race_release.set()
        emit_patcher.stop()
        if r1.is_alive():
            r1.join(timeout=10)
        if r2.is_alive():
            r2.join(timeout=10)

    assert not r1.is_alive() and not r2.is_alive()
    assert len(refusals) == 1, (
        f"the loser must refuse the winner's committed reading "
        f"(got {len(refusals)} refusals)")
    assert _count0("Event", "id", race_id)
    race_records = [r for r in _journal(journal)
                    if r.get("type") == "EventRecorded" and r.get("id") == race_id]
    assert len(race_records) == 1
    assert race_records[0]["quantityMinor"] == 15

    # Truth-store-only quantity Object/Point: one-sided strips and a
    # shared-evidence clash are refused from the truth store, and a complete
    # 3-key delete removes the stored quantity keys in `_lookup_nodes_in_record`.
    _publish_cache_fold_denial()
    obj = sdk._create_object("Tranche", "indicator",
                             **quantity_props(42, unit="orgs"))
    _publish_cache_fold_denial()
    pt = sdk._create_point("statement", "Quantity point",
                           **quantity_props(42, unit="orgs"))
    obj_id, pid = obj["id"], pt["id"]
    assert _count0("Object", "id", obj_id)
    assert _count0("Point", "id", pid)
    before = len(_journal(journal))
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(obj_id, unit=None)
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(pid, unit=None)
    with pytest.raises(QuantityValueError):
        sdk._update_point(pid, unit=None)
    with pytest.raises(PercentValueError):
        sdk.update_knowledge(
            obj_id, **money_props(1900, "USD", minor_unit_exponent=2,
                                  verbatim="$19"))
    assert len(_journal(journal)) == before

    _publish_cache_fold_denial()
    sdk.update_knowledge(obj_id, quantityMinor=None, quantityExponent=None,
                         unit=None)
    rec = sdk._lookup_nodes_in_record([obj_id], labels=("Object",)).get(obj_id)
    assert rec is not None
    assert "quantityMinor" not in rec[1]
    assert "quantityExponent" not in rec[1]
    assert "unit" not in rec[1]

    # A follow-up money write (verbatim "$19") is now ADMITTED — the 3-key
    # delete removed the stored quantity, so nothing clashes — and the delete
    # survives rebuild_all (no quantity resurrection).
    _publish_cache_fold_denial()
    sdk.update_knowledge(
        obj_id, **money_props(1900, "USD", minor_unit_exponent=2,
                              verbatim="$19"))
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    rec = sdk._lookup_nodes_in_record([obj_id], labels=("Object",)).get(obj_id)
    assert rec is not None
    assert "quantityMinor" not in rec[1]
    assert "quantityExponent" not in rec[1]
    assert "unit" not in rec[1]

    # Point 3-key delete + a shared-evidence verbatim clash under denial.
    with pytest.raises(PercentValueError):
        sdk.update_knowledge(
            pid, **money_props(1900, "USD", minor_unit_exponent=2,
                               verbatim="$19"))
    _publish_cache_fold_denial()
    sdk.update_knowledge(pid, quantityMinor=None, quantityExponent=None,
                         unit=None)
    rec_pt = sdk._lookup_nodes_in_record([pid], labels=("Point",)).get(pid)
    assert rec_pt is not None
    assert "quantityMinor" not in rec_pt[1]
    assert "quantityExponent" not in rec_pt[1]
    assert "unit" not in rec_pt[1]

    # An ordinary Point quantity edit under CacheFoldDenial emits PointRevised
    # ONLY (zero EntityMutated), through BOTH the dedicated `_update_point` and
    # a `str`-subclass key on `update_knowledge`, and replays identically.
    _publish_cache_fold_denial()
    pt2 = sdk._create_point("statement", "Ordinary point",
                            **quantity_props(15, unit="orgs"))
    pt2_id = pt2["id"]
    assert _count0("Point", "id", pt2_id)
    before = len(_journal(journal))
    _publish_cache_fold_denial()
    sdk._update_point(pt2_id, quantityMinor=19)
    _publish_cache_fold_denial()
    sdk.update_knowledge(pt2_id, **{_KHash("quantityMinor"): 25})
    tail = _journal(journal)[before:]
    pt_rev = [r for r in tail
              if r.get("type") == "PointRevised" and r.get("id") == pt2_id]
    assert len(pt_rev) == 2
    assert sorted(r["quantityMinor"] for r in pt_rev) == [19, 25]
    assert not [r for r in tail
                if r.get("type") == "EntityMutated" and r.get("id") == pt2_id]

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", pt2_id) == (25, 0, "orgs")

    # Real FalkorDB-vs-truth disagreement: the graph row is unquantified while
    # the truth holds (19, 0, "orgs"), so a one-sided `unit=None` strip must
    # refuse from the truth rather than grade the stale graph as empty.
    stale_unq = sdk._create_point("statement", "Stale unquantified")
    _publish_cache_fold_denial()
    sdk.update_knowledge(stale_unq["id"],
                         **quantity_props(19, unit="orgs"))
    assert _components(sdk, "Point", "id", stale_unq["id"]) == (
        None, None, None)
    _publish_cache_fold_denial()
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(stale_unq["id"], unit=None)
    rec_unq = sdk._lookup_nodes_in_record(
        [stale_unq["id"]], labels=("Point",)).get(stale_unq["id"])
    assert rec_unq is not None and rec_unq[1]["quantityMinor"] == 19

    # Stale graph row (15, 0, "orgs") with a truth 3-key delete: the stored
    # quantity is gone, so a money + verbatim write is admitted and survives
    # rebuild.
    stale_pt = sdk._create_point("statement", "Stale point",
                                 **quantity_props(15, unit="orgs"))
    _publish_cache_fold_denial()
    sdk.update_knowledge(stale_pt["id"], quantityMinor=None,
                         quantityExponent=None, unit=None)
    assert _components(sdk, "Point", "id", stale_pt["id"]) == (15, 0, "orgs")
    rec_stale = sdk._lookup_nodes_in_record(
        [stale_pt["id"]], labels=("Point",)).get(stale_pt["id"])
    assert rec_stale is not None
    assert "quantityMinor" not in rec_stale[1]
    assert "quantityExponent" not in rec_stale[1]
    assert "unit" not in rec_stale[1]
    _publish_cache_fold_denial()
    sdk.update_knowledge(
        stale_pt["id"], **money_props(1900, "USD", minor_unit_exponent=2,
                                      verbatim="$19"))
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", stale_pt["id"]) == (
        None, None, None)
    assert _node(sdk, "Point", "id", stale_pt["id"]).get("verbatim") == "$19"

    # Multi-label shared-id lookup preservation: separate labels sharing one id
    # are reconstructed independently from the journal (an `ObjectRegistered`
    # can no longer clobber an `EventRecorded` / `PointAdded` on the same id).
    shared_id = "shared-multi-label"
    for rec in (
        {"type": "PointAdded", "point": {"id": shared_id, "content": "pt",
                                         "quantityMinor": 15,
                                         "quantityExponent": 0,
                                         "unit": "orgs"}},
        {"type": "ObjectRegistered", "id": shared_id, "name": "obj",
         "quantityMinor": 42, "quantityExponent": 0, "unit": "orgs"},
        {"type": "EventRecorded", "id": shared_id, "eventKind": "measurement",
         "quantityMinor": 15, "quantityExponent": 0, "unit": "orgs"},
    ):
        with journal.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    by_label = sdk._lookup_nodes_by_label_in_record(
        [shared_id], labels=("Point", "Object", "Event"))
    assert by_label[("Point", shared_id)]["quantityMinor"] == 15
    assert by_label[("Object", shared_id)]["quantityMinor"] == 42
    assert by_label[("Event", shared_id)]["eventKind"] == "measurement"

    # non-`:Point` `_KHash` under `_ue_cache_denial`: a `str`-subclass quantity
    # key on an Object update survives the cache-denied write.
    _publish_cache_fold_denial()
    khash_obj = sdk._create_object("KHash obj", "indicator",
                                   **quantity_props(15, unit="orgs"))
    _publish_cache_fold_denial()
    khash_out = sdk.update_knowledge(
        khash_obj["id"], **{_KHash("quantityMinor"): 19})
    assert isinstance(khash_out, dict)
    assert khash_out.get("quantityMinor") == 19
    _publish_cache_fold_denial()
    khash_kind = sdk.update_knowledge(
        khash_obj["id"], **{_KHash("objectKind"): "tool"})
    assert isinstance(khash_kind, dict)
    assert khash_kind.get("objectKind") == "tool"
    assert [r for r in _journal(journal)
            if r.get("type") == "EntityMutated"
            and r.get("id") == khash_obj["id"]
            and (r.get("state") or {}).get("objectKind") == "tool"]
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Object", "id", khash_obj["id"]) == (19, 0, "orgs")

    # Source URL journal resolution + degrade_read on Object/Source.
    src = sdk._create_source("https://x.example/src", "document",
                             **quantity_props(42, unit="orgs"))
    src_api = EventAPI(EventLog(str(journal)), initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        src_api.emit_belief("EntityMutated", id=src["url"], label="Source",
                            op="revise", state={"unit": None})

    class _Boom:
        def ro_query(self, *a, **k):
            raise OSError("transient graph read failure")

    real_g = sdk._get_proj().g
    try:
        sdk._get_proj().g = _Boom()
        degrade_api = EventAPI(EventLog(str(journal)),
                               initiated_by="extractor",
                               projection=sdk._get_proj())
        with pytest.raises(QuantityValueError):
            degrade_api.emit_belief(
                "EntityMutated", id=khash_obj["id"], label="Object",
                op="revise", state={"unit": None})
        with pytest.raises(QuantityValueError):
            degrade_api.emit_belief(
                "EntityMutated", id=src["url"], label="Source",
                op="revise", state={"unit": None})
        # A non-canonical label folds as a miss even when the graph read
        # fails, and an id absent from the journal has no prior state to
        # establish (fail closed).
        degrade_api.emit_belief(
            "EntityMutated", id=khash_obj["id"], label="NotALabel",
            op="revise", state={"unit": None})
        with pytest.raises(ReadingValueImmutableError):
            degrade_api.emit_belief(
                "EntityMutated", id="absent-from-journal", label="Object",
                op="revise", state={"unit": None})
    finally:
        sdk._get_proj().g = real_g

    # Fresh SDK (no skipped writes yet): direct private doors keep the
    # CacheFoldDenial scope across their value guards, and inline provenance
    # stays unwired while the fold is denied.
    def _fresh(name):
        evdir = tmp_path / f"{name}-events"
        evdir.mkdir()
        jpath = evdir / "events.jsonl"
        fresh = TortoiseSDK(str(tmp_path / f"{name}.db"),
                            event_log_path=str(jpath))
        assert not fresh._get_event_log().has_cache_skipped()
        return fresh, jpath

    fs_pt, j_pt = _fresh("fresh-pt")
    try:
        pt_id = "fresh-journal-point"
        EventLog(str(j_pt)).append({
            "type": "PointAdded",
            "point": {"id": pt_id, "content": "Fresh journal point",
                      **quantity_props(15, unit="orgs")}})
        _publish_cache_fold_denial()
        with pytest.raises(QuantityValueError):
            fs_pt._update_point(pt_id, unit=None)
        _publish_cache_fold_denial()
        fs_pt._update_point(pt_id, quantityMinor=19)
        assert _node_count(fs_pt, "Point", "id", pt_id) == 0
        assert [r for r in _journal(j_pt)
                if r.get("type") == "PointRevised"
                and r.get("id") == pt_id
                and r.get("quantityMinor") == 19]
    finally:
        fs_pt.close()

    fs_ue, j_ue = _fresh("fresh-ue")
    try:
        obj_id = "fresh-journal-object"
        EventLog(str(j_ue)).append({
            "type": "ObjectRegistered", "id": obj_id, "name": "Fresh obj",
            **quantity_props(15, unit="orgs")})
        _publish_cache_fold_denial()
        with pytest.raises(QuantityValueError):
            fs_ue._update_entity(obj_id, unit=None)
        _publish_cache_fold_denial()
        ue_out = fs_ue._update_entity(obj_id, quantityMinor=19)
        assert isinstance(ue_out, dict)
        assert _node_count(fs_ue, "Object", "id", obj_id) == 0
        assert [r for r in _journal(j_ue)
                if r.get("type") == "EntityMutated"
                and r.get("id") == obj_id
                and (r.get("state") or {}).get("quantityMinor") == 19]
    finally:
        fs_ue.close()

    fs_ce, j_ce = _fresh("fresh-ce")
    try:
        _publish_cache_fold_denial()
        fs_ce._create_entity(
            "Object", "fresh-direct-object",
            {"name": "Fresh direct", "objectKind": "indicator"},
            "ObjectRegistered")
        assert _node_count(fs_ce, "Object", "id", "fresh-direct-object") == 0
        assert [r for r in _journal(j_ce)
                if r.get("type") == "ObjectRegistered"
                and r.get("id") == "fresh-direct-object"]
        reading_ev_id = "fresh-direct-event"
        _publish_cache_fold_denial()
        ev_under_denial = fs_ce._create_entity(
            "Event", reading_ev_id,
            {"eventKind": "measurement",
             **quantity_props(15, unit="orgs")},
            "EventRecorded")
        assert isinstance(ev_under_denial, dict)
        assert ev_under_denial.get("eventKind") == "measurement"
        assert _node_count(fs_ce, "Event", "id", reading_ev_id) == 0
        assert [r for r in _journal(j_ce)
                if r.get("type") == "EventRecorded"
                and r.get("id") == reading_ev_id
                and r.get("eventKind") == "measurement"]
    finally:
        fs_ce.close()

    fs_ce_ev, j_ce_ev = _fresh("fresh-ce-ev")
    try:
        eid = "fresh-direct-reading"
        EventLog(str(j_ce_ev)).append({
            "type": "EventRecorded", "id": eid, "eventId": eid,
            "eventKind": "measurement",
            **quantity_props(15, unit="orgs")})
        assert not EventLog(str(j_ce_ev)).has_cache_skipped()
        _publish_cache_fold_denial()
        with pytest.raises(ReadingValueImmutableError):
            fs_ce_ev._create_entity(
                "Event", eid,
                {"eventKind": "measurement",
                 **quantity_props(19, unit="orgs")},
                "EventRecorded")
    finally:
        fs_ce_ev.close()

    fs_src, _j_src = _fresh("fresh-src")
    try:
        _publish_cache_fold_denial()
        with mock.patch.object(fs_src, "_link_source_to_entity",
                               side_effect=AssertionError(
                                   "inline source must stay unwired")):
            inline = fs_src.create_entity(
                "object", "Inline sourced", objectKind="indicator",
                source={"url": "https://x.example/inline-src"})
        assert inline["provenance"]["gap"]["code"] == "source_unwired"
        assert _node_count(fs_src, "Object", "id",
                           inline["node"]["id"]) == 0
        assert _node_count(fs_src, "Source", "url",
                           "https://x.example/inline-src") == 0
    finally:
        fs_src.close()

    # Multi-label + truth Source closed-surface refusal: both labels share one
    # id in the truth journal, the live graph is cache-denied/empty, and the
    # undeclared payload must still be refused as a :Source write.
    fs_ts, j_ts = _fresh("truth-source-guard")
    try:
        truth_src_id = "truth-source-multi"
        truth_src_url = "https://x.example/truth-src"
        EventLog(str(j_ts)).append({
            "type": "ObjectRegistered", "id": truth_src_id,
            "name": "multi", "objectKind": "indicator"})
        EventLog(str(j_ts)).append({
            "type": "SourceCreated", "id": truth_src_id,
            "url": truth_src_url,
            "documentKind": "report"})
        _targets = fs_ts._lookup_entity_for_update_in_record(truth_src_id)
        assert {lbl for lbl, _jid, _props in _targets} == {
            "Object", "Source"}
        assert fs_ts._lookup_source_by_url_in_record(truth_src_url)[
            "documentKind"] == "report"
        _before_ts = len(_journal(j_ts))
        _publish_cache_fold_denial()
        with pytest.raises(ValueError, match="cannot be set on a :Source"):
            fs_ts._update_entity(truth_src_id, text="underived body")
        _publish_cache_fold_denial()
        with pytest.raises(ValueError, match="on a :Source"):
            fs_ts.update_knowledge(truth_src_id, content="retired body")
        _publish_cache_fold_denial()
        with pytest.raises(ValueError, match="metered"):
            fs_ts._update_entity(truth_src_id, documentKind="transcript")
        _publish_cache_fold_denial()
        with pytest.raises(ValueError, match="metered"):
            fs_ts._update_entity(truth_src_url, documentKind="transcript")
        assert len(_journal(j_ts)) == _before_ts

        # A LIVE graph Source (`_is_source` already true) whose truth journal
        # carries the metered documentKind: the demotion guard must still
        # consult the truth store.
        clear_cache_fold_denial()
        stale_src = fs_ts._create_source(
            "https://x.example/stale-doc", "document")
        stale_url = stale_src["url"]
        stale_id = stale_src.get("id") or stale_url
        EventLog(str(j_ts)).append({
            "type": "SourceVersioned", "id": stale_id, "url": stale_url,
            "documentKind": "report"})
        _before_stale = len(_journal(j_ts))
        _publish_cache_fold_denial()
        with pytest.raises(ValueError, match="metered"):
            fs_ts._update_entity(stale_url, documentKind="transcript")
        assert len(_journal(j_ts)) == _before_stale
    finally:
        fs_ts.close()

    # JSONL replay: creation re-emits merge non-null props (preserving a
    # prior value and measurement kind), EntityMutated state ops are
    # canonical-label scoped on a shared id, and Source id/url/canonical
    # aliases stay isolated per Source across a partial SourceVersioned and a
    # delete that clears the alias.
    lookup_events = tmp_path / "lookup-events"
    lookup_events.mkdir()
    lookup_journal = lookup_events / "events.jsonl"
    lookup_sdk = TortoiseSDK(str(tmp_path / "lookup.db"),
                             event_log_path=str(lookup_journal))
    # Mocked Postgres record scope: consulted even with no unprojected writes,
    # and a shared id resolves ALL labels (no early break) so update_knowledge
    # sees both the Point quantity and the measurement Event.
    from tortoise import record_projection as rp
    from tortoise import record_serve
    from tortoise.source_identity import normalize_source_url

    shared_pg = "shared-pg-id"
    pg_src_node = "src-pg-node"
    pg_src_url = "https://x.example/pg?utm_source=1"
    pg_src_canon = normalize_source_url(pg_src_url)
    pg_nodes = {
        ("Point", shared_pg): {
            "id": shared_pg, "quantityMinor": 15,
            "quantityExponent": 0, "unit": "orgs"},
        ("Event", shared_pg): {
            "id": shared_pg, "eventId": shared_pg,
            "eventKind": "measurement", "quantityMinor": 15,
            "quantityExponent": 0, "unit": "orgs"},
        ("Source", pg_src_node): {
            "id": pg_src_node, "url": pg_src_url,
            "quantityMinor": 15, "quantityExponent": 0, "unit": "orgs"},
    }
    pg_src_alt = "https://x.example/pg?utm_source=2"
    pg_source_row = {
        "node_key": pg_src_node,
        "url": pg_src_url,
        "canonical_url": pg_src_canon,
    }

    class _FakeCursor:
        def __init__(self, conn_ref):
            self._conn = conn_ref
            self._sql = ""
            self._params = ()
            self._row = None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._sql = sql
            self._params = tuple(params or ())
            self._row = None
            if sql in rp.TENANT_GUC_PROLOGUE_SQLS:
                self._conn.tenant_org_id = self._params[0] if self._params else None
                return None
            if sql == rp.TENANT_SCOPE_SQL:
                self._row = (self._conn.tenant_org_id, False)
                return None
            if "FROM public.source" not in sql:
                return None
            # RLS: an unscoped read of public.source returns ZERO rows.
            if self._conn.tenant_org_id != "team-pg":
                return None
            assert self._params[:2] == ("team-pg", "graph-pg"), self._params
            import re
            cols = re.findall(r"(\w+)\s*=\s*ANY\(%s\)", sql)
            cands = self._params[2:]
            assert len(cols) == len(cands), (sql, self._params)
            assert all(col in pg_source_row for col in cols), cols
            if any(pg_source_row[col] in list(cand)
                   for col, cand in zip(cols, cands, strict=True)):
                self._row = (pg_source_row["node_key"],)
            return None

        def fetchone(self):
            return self._row

    class _FakeConn(Psycopg2ConnectionDouble):
        def __init__(self):
            self.tenant_org_id = None

        def cursor(self):
            return _FakeCursor(self)

    @contextlib.contextmanager
    def _fake_open_record():
        yield _FakeConn()

    def _fake_read_node(_conn, *, org_id, graph_id, label, key):
        assert org_id == "team-pg" and graph_id == "graph-pg"
        return pg_nodes.get((label, key))

    with mock.patch.object(TortoiseSDK, "_pg_record_scope",
                           return_value=("team-pg", "graph-pg")), \
         mock.patch.object(TortoiseSDK, "_open_pg_record",
                           staticmethod(_fake_open_record)), \
         mock.patch.object(record_serve, "read_node", _fake_read_node):
        assert not lookup_sdk._has_unprojected_jsonl_writes()
        pg_rows = lookup_sdk._truth_store_value_rows(
            shared_pg, labels=("Point", "Event"),
            graph_rows_empty=False)
        assert set(pg_rows) == {":Point", ":Event"}
        assert pg_rows[":Point"]["quantityMinor"] == 15
        assert pg_rows[":Event"]["eventKind"] == "measurement"
        with pytest.raises(ReadingValueImmutableError):
            lookup_sdk.update_knowledge(
                shared_pg, **quantity_props(19, unit="orgs"))
        pg_src_rows = lookup_sdk._lookup_nodes_by_label_in_record(
            [pg_src_url], labels=("Source",))
        assert pg_src_rows[("Source", pg_src_url)]["quantityMinor"] == 15
        for _q in (pg_src_alt, pg_src_canon):
            row = lookup_sdk._lookup_nodes_by_label_in_record(
                [_q], labels=("Source",))
            assert row[("Source", _q)]["quantityMinor"] == 15
            lsu_pg = lookup_sdk._lookup_source_by_url_in_record(_q)
            assert lsu_pg is not None and lsu_pg["quantityMinor"] == 15
            with pytest.raises(QuantityValueError):
                lookup_sdk.update_knowledge(_q, unit=None)

    try:
        def _append(rec):
            with lookup_journal.open("a") as f:
                f.write(json.dumps(rec) + "\n")

        reemit_id = "reemit-shared"
        _append({"type": "PointAdded", "point": {
            "id": reemit_id, "content": "pt",
            "quantityMinor": 15, "quantityExponent": 0, "unit": "orgs",
            "verbatim": "15 orgs"}})
        _append({"type": "PointAdded", "point": {
            "id": reemit_id, "content": "pt re-emitted"}})
        _append({"type": "EventRecorded", "id": reemit_id,
                 "eventKind": "measurement", "quantityMinor": 15,
                 "quantityExponent": 0, "unit": "orgs"})
        _append({"type": "EventRecorded", "id": reemit_id,
                 "content": "event re-emitted"})
        reemit = lookup_sdk._lookup_nodes_by_label_in_record(
            [reemit_id], labels=("Point", "Event"))
        assert reemit[("Point", reemit_id)]["quantityMinor"] == 15
        assert reemit[("Point", reemit_id)]["verbatim"] == "15 orgs"
        assert reemit[("Event", reemit_id)]["eventKind"] == "measurement"
        assert reemit[("Event", reemit_id)]["quantityMinor"] == 15

        shared2 = "shared-mutate"
        _append({"type": "PointAdded", "point": {
            "id": shared2, "content": "pt", "quantityMinor": 15,
            "quantityExponent": 0, "unit": "orgs"}})
        _append({"type": "ObjectRegistered", "id": shared2, "name": "obj",
                 "quantityMinor": 42, "quantityExponent": 0,
                 "unit": "orgs"})
        _append({"type": "EventRecorded", "id": shared2,
                 "eventKind": "measurement", "quantityMinor": 15,
                 "quantityExponent": 0, "unit": "orgs"})
        _append({"type": "EntityMutated", "id": shared2, "label": "Object",
                 "op": "revise", "state": {"quantityMinor": 7}})
        _append({"type": "EntityMutated", "id": shared2, "label": "Bogus",
                 "op": "revise", "state": {"quantityMinor": 99}})
        mut = lookup_sdk._lookup_nodes_by_label_in_record(
            [shared2], labels=("Point", "Object", "Event"))
        assert mut[("Point", shared2)]["quantityMinor"] == 15
        assert mut[("Object", shared2)]["quantityMinor"] == 7
        assert mut[("Event", shared2)]["eventKind"] == "measurement"
        _append({"type": "EntityMutated", "id": shared2, "label": "Object",
                 "op": "delete"})
        after_del = lookup_sdk._lookup_nodes_by_label_in_record(
            [shared2], labels=("Point", "Object", "Event"))
        assert ("Object", shared2) not in after_del
        assert after_del[("Point", shared2)]["quantityMinor"] == 15
        assert after_del[("Event", shared2)]["eventKind"] == "measurement"

        sid_a, sid_b = "src-iso-a", "src-iso-b"
        url_a = "https://x.example/iso-a?utm_source=1"
        canon_a = normalize_source_url(url_a)
        url_b = "https://x.example/iso-b"
        canon_b = normalize_source_url(url_b)
        _append({"type": "SourceCreated", "id": sid_a, "url": url_a,
                 "quantityMinor": 15, "quantityExponent": 0,
                 "unit": "orgs"})
        _append({"type": "SourceCreated", "id": sid_b, "url": url_b,
                 "quantityMinor": 42, "quantityExponent": 0,
                 "unit": "orgs"})
        _append({"type": "SourceVersioned", "id": sid_a,
                 "quantityMinor": 25})
        src_a = lookup_sdk._lookup_nodes_by_label_in_record(
            [canon_a], labels=("Source",))
        assert src_a[("Source", canon_a)]["quantityMinor"] == 25
        src_b = lookup_sdk._lookup_nodes_by_label_in_record(
            [url_b], labels=("Source",))
        assert src_b[("Source", url_b)]["quantityMinor"] == 42

        # SourceCreated(id) -> SourceVersioned(id,url) resolves by url/canon
        # (both LNB and LSU), keeping distinct Sources isolated.
        sid_c = "src-iso-c"
        url_c = "https://x.example/iso-c"
        canon_c = normalize_source_url(url_c)
        _append({"type": "SourceCreated", "id": sid_c,
                 "content": "c", "quantityMinor": 33})
        _append({"type": "SourceVersioned", "id": sid_c, "url": url_c})
        for _q in (url_c, canon_c, url_c + "?utm_source=1", sid_c):
            row = lookup_sdk._lookup_nodes_by_label_in_record(
                [_q], labels=("Source",))
            assert row[("Source", _q)]["quantityMinor"] == 33
        lsu_c = lookup_sdk._lookup_source_by_url_in_record(canon_c)
        assert lsu_c is not None and lsu_c["quantityMinor"] == 33
        lsu_c_utm = lookup_sdk._lookup_source_by_url_in_record(
            url_c + "?utm_source=1")
        assert lsu_c_utm is not None and lsu_c_utm["quantityMinor"] == 33
        assert lookup_sdk._lookup_nodes_by_label_in_record(
            [url_b], labels=("Source",))[("Source", url_b)][
                "quantityMinor"] == 42

        # EntityMutated(Source, revise) addressed by ?utm_source=1 / canon;
        # a state url rename binds the new url+canon to the same slot.
        _append({"type": "EntityMutated", "id": url_b + "?utm_source=1",
                 "label": "Source", "op": "revise",
                 "state": {"quantityMinor": 7}})
        _append({"type": "EntityMutated", "id": canon_b,
                 "label": "Source", "op": "revise",
                 "state": {"quantityMinor": 8}})
        mutate_new_url = "https://x.example/iso-b-renamed"
        _append({"type": "EntityMutated", "id": canon_b, "label": "Source",
                 "op": "revise", "state": {"url": mutate_new_url}})
        for _q in (sid_b, mutate_new_url, normalize_source_url(mutate_new_url)):
            row = lookup_sdk._lookup_nodes_by_label_in_record(
                [_q], labels=("Source",))
            assert row[("Source", _q)]["quantityMinor"] == 8
            assert row[("Source", _q)]["url"] == mutate_new_url
            lsu_mut = lookup_sdk._lookup_source_by_url_in_record(_q)
            assert lsu_mut is not None
            assert lsu_mut["quantityMinor"] == 8
            assert lsu_mut["url"] == mutate_new_url
        # The rename evicts the old url/canon aliases: they miss, and a new
        # Source at the reused old URL is isolated from the renamed slot.
        for _old in (url_b, canon_b, url_b + "?utm_source=2"):
            assert ("Source", _old) not in (
                lookup_sdk._lookup_nodes_by_label_in_record(
                    [_old], labels=("Source",)))
            assert lookup_sdk._lookup_source_by_url_in_record(_old) is None
        _append({"type": "SourceCreated", "id": "src-reused-b",
                 "url": url_b, **quantity_props(11, unit="orgs")})
        reused = lookup_sdk._lookup_nodes_by_label_in_record(
            [url_b], labels=("Source",))
        assert reused[("Source", url_b)]["quantityMinor"] == 11
        assert lookup_sdk._lookup_nodes_by_label_in_record(
            [mutate_new_url], labels=("Source",))[
                ("Source", mutate_new_url)]["quantityMinor"] == 8

        # Delete addressed by canon_a, queried by the source's sid (and by its
        # canon), drops the slot and every pointing key.
        _append({"type": "EntityMutated", "id": canon_a, "label": "Source",
                 "op": "delete"})
        assert ("Source", sid_a) not in (
            lookup_sdk._lookup_nodes_by_label_in_record(
                [sid_a], labels=("Source",)))
        assert lookup_sdk._lookup_source_by_url_in_record(sid_a) is None
        assert ("Source", canon_a) not in (
            lookup_sdk._lookup_nodes_by_label_in_record(
                [canon_a], labels=("Source",)))
        _append({"type": "SourceVersioned", "id": sid_a,
                 "quantityMinor": 99})
        gone = lookup_sdk._lookup_nodes_by_label_in_record(
            [canon_a], labels=("Source",))
        assert ("Source", canon_a) not in gone

        # DocumentCreated keyed by its id (a tracking URL): u = id, and both
        # the id and its canonical form resolve to the same Source slot.
        doc_utm = "https://x.example/doc?utm_source=1"
        doc_canon = normalize_source_url(doc_utm)
        _append({"type": "DocumentCreated", "id": doc_utm,
                 "quantityMinor": 51, "quantityExponent": 0,
                 "unit": "orgs"})
        for _q in (doc_utm, doc_canon):
            row = lookup_sdk._lookup_nodes_by_label_in_record(
                [_q], labels=("Source",))
            assert row[("Source", _q)]["quantityMinor"] == 51
        lsu_doc = lookup_sdk._lookup_source_by_url_in_record(doc_canon)
        assert lsu_doc is not None and lsu_doc["quantityMinor"] == 51
    finally:
        lookup_sdk.close()


def test_18054_funding_agreement_coexists_money_and_quantity_with_terminal_outcomes_and_declared_relations(q_env):
    """#18054 — one `fundingAgreement` carries money + non-cash quantity side-by-side,
    transitions to `declined`/`withdrawn` terminal outcomes, wires declared relations
    without undeclared-pair warnings, and survives journal replay intact."""
    from pathlib import Path

    from tortoise import pipeline as P
    from tortoise.money import read_money_value
    from tortoise.pack_registry import PackRegistry

    sdk, events, _journal = q_env
    reg = PackRegistry(Path(__file__).resolve().parent.parent / "packs")
    assert reg.load_all() == 9, reg.errors
    fin_decl = reg.get_pack("finance").kind_defs["fundingAgreement"]["pipeline"]

    grantor = sdk.create_entity("subject", "Open Compute Foundation",
                                props={"subjectKind": "core:organization"})
    applicant = sdk.create_entity("subject", "Research Collective",
                                  props={"subjectKind": "core:organization"})
    project = sdk.create_entity("object", "Open-Model Synthesis Study",
                                props={"objectKind": "core:Project"})
    goal = sdk.create_entity("object", "Lower inference unit economics",
                             props={"objectKind": "core:goal"})

    grant_a = sdk.create_entity(
        "object",
        "Compute Grant A",
        props={
            "objectKind": "finance:fundingAgreement",
            **money_props(1_040_000, currency="USD", minor_unit_exponent=2),
            **quantity_props(2600, unit="H100_gpu_hours", quantity_exponent=0),
        },
    )
    grant_b = sdk.create_entity(
        "object",
        "Compute Grant B",
        props={
            "objectKind": "finance:fundingAgreement",
            **quantity_props(500, unit="gpu_hours", quantity_exponent=0),
        },
    )

    def _eid(res: dict) -> str:
        return (res.get("node") or res)["id"]

    grantor_id = _eid(grantor)
    applicant_id = _eid(applicant)
    project_id = _eid(project)
    goal_id = _eid(goal)
    grant_a_id = _eid(grant_a)
    grant_b_id = _eid(grant_b)

    assert P.advance_stage(
        sdk, grant_a_id, "finance:fundingAgreement", "applied", declared=fin_decl
    ).applied is True
    assert P.advance_stage(
        sdk, grant_b_id, "finance:fundingAgreement", "applied", declared=fin_decl
    ).applied is True

    # Partial updates to each value group leave the sibling group untouched.
    sdk.update_knowledge(grant_a_id, props={"quantityMinor": 2000})
    node_a = _node(sdk, "Object", "id", grant_a_id)
    assert read_money_value(node_a) == ("USD", 1_040_000, 2)
    assert read_quantity_value(node_a) == (2000, 0, "H100_gpu_hours")

    sdk.update_knowledge(grant_a_id, props={"amountMinor": 800_000})
    node_a = _node(sdk, "Object", "id", grant_a_id)
    assert read_money_value(node_a) == ("USD", 800_000, 2)
    assert read_quantity_value(node_a) == (2000, 0, "H100_gpu_hours")

    # Malformed quantity update is refused without disturbing stored money.
    with pytest.raises(QuantityValueError):
        sdk.update_knowledge(grant_a_id, props={"unit": None})
    node_a = _node(sdk, "Object", "id", grant_a_id)
    assert read_money_value(node_a) == ("USD", 800_000, 2)
    assert read_quantity_value(node_a) == (2000, 0, "H100_gpu_hours")

    # Terminal non-awarded pipeline transitions (`declined`/`lost` and `withdrawn`/`withdrawn`).
    move_a = P.advance_stage(sdk, grant_a_id, "finance:fundingAgreement", "declined", declared=fin_decl)
    assert move_a.applied is True, move_a
    cur_a = P.current_stage(sdk._get_proj().g, grant_a_id)
    assert cur_a["stageId"] == "declined"
    assert cur_a["slot"] == "terminal"
    assert cur_a["outcome"] == "lost"
    assert cur_a["isClosed"] is True
    # A declined grant stays closed against an ordinary move without reopen=True.
    resurrect = P.advance_stage(sdk, grant_a_id, "finance:fundingAgreement", "awarded", declared=fin_decl)
    assert resurrect.applied is False and resurrect.reason == "terminal-guard"

    move_b = P.advance_stage(sdk, grant_b_id, "finance:fundingAgreement", "withdrawn", declared=fin_decl)
    assert move_b.applied is True, move_b
    cur_b = P.current_stage(sdk._get_proj().g, grant_b_id)
    assert cur_b["stageId"] == "withdrawn"
    assert cur_b["slot"] == "terminal"
    assert cur_b["outcome"] == "withdrawn"
    assert cur_b["isClosed"] is True

    # Declared finance:fundingAgreement relations emit zero undeclared_relation_pair warnings.
    for rel, target_id in (
        ("grantedBy", grantor_id),
        ("ownedBy", applicant_id),
        ("funds", project_id),
        ("addresses", goal_id),
    ):
        res = sdk.link_entities(rel, grant_a_id, target_id)
        warnings = (res or {}).get("warnings") or []
        undeclared = [w for w in warnings if isinstance(w, dict) and w.get("code") == "undeclared_relation_pair"]
        assert undeclared == [], (rel, warnings)

    # Journal replay preserves both money and quantity plus terminal stage state.
    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    replayed_a = _node(sdk, "Object", "id", grant_a_id)
    assert read_money_value(replayed_a) == ("USD", 800_000, 2)
    assert read_quantity_value(replayed_a) == (2000, 0, "H100_gpu_hours")
    assert replayed_a.get("pipelineStageId") == "declined"
    assert replayed_a.get("pipelineOutcome") == "lost"
    replayed_b = _node(sdk, "Object", "id", grant_b_id)
    assert read_quantity_value(replayed_b) == (500, 0, "gpu_hours")
    assert replayed_b.get("pipelineStageId") == "withdrawn"
    assert replayed_b.get("pipelineOutcome") == "withdrawn"
