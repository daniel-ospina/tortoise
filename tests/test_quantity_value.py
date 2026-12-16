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
from collections import OrderedDict
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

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
from tortoise.projection import _replay_write_scope, fold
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
        if cypher.startswith("MATCH (e:Event) WHERE e.id"):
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

    # _decode_reading_row edge cases (12-column row).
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


def test_cache_fold_denial_value_guards_and_truth_store_fallback(q_env, tmp_path):
    sdk, events, journal = q_env
    indicator = sdk._create_object("Paying orgs", "indicator")
    observation_time = "2026-12-12T00:00:00Z"
    qp = quantity_props(19, unit="orgs")

    # A reading Event created under CacheFoldDenial lands in the truth store
    # (the journal), NOT the derived graph — then every subsequent value edit,
    # reclass and EventAPI write is refused from the truth-store fallback.
    _publish_cache_fold_denial()
    ev = _reading(sdk, indicator["id"], 15, at=observation_time)
    ev_id = ev["id"]
    assert sdk._get_proj().g.ro_query(
        "MATCH (e:Event {id:$id}) RETURN count(e)",
        params={"id": ev_id}).result_set[0][0] == 0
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

    # Concurrent: TWO writers race to create the SAME id that already holds a
    # cache-skipped reading — both must refuse (the per-id lock serializes the
    # lookup→commit so neither can rewrite the winner's value).
    race_id = "cf-race-1"
    _publish_cache_fold_denial()
    sdk.create_entity("event", "race", _server_id=race_id,
                      eventKind="measurement",
                      **quantity_props(15, unit="orgs"))
    refusals: list[int] = []
    barrier = threading.Barrier(2)

    def _race_create():
        barrier.wait(timeout=10)
        try:
            sdk.create_entity("event", "race", _server_id=race_id,
                              eventKind="measurement", **qp)
        except ReadingValueImmutableError:
            refusals.append(1)

    racers = [threading.Thread(target=_race_create) for _ in range(2)]
    for t in racers:
        t.start()
    for t in racers:
        t.join(timeout=15)
    assert not any(t.is_alive() for t in racers)
    assert len(refusals) == 2, (
        f"both concurrent writers must refuse (got {len(refusals)} refusals)")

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
    assert rec[1].get("quantityMinor") is None
    assert rec[1].get("quantityExponent") is None
    assert rec[1].get("unit") is None

    # An ordinary Point quantity edit under CacheFoldDenial emits PointRevised
    # ONLY (zero EntityMutated), including through a `str`-subclass key, and
    # replays identically after rebuild_all.
    _publish_cache_fold_denial()
    pt2 = sdk._create_point("statement", "Ordinary point",
                            **quantity_props(15, unit="orgs"))
    pt2_id = pt2["id"]
    before = len(_journal(journal))
    _publish_cache_fold_denial()
    sdk.update_knowledge(pt2_id, **quantity_props(19, unit="orgs"))
    _publish_cache_fold_denial()
    sdk.update_knowledge(pt2_id, **{_KHash("quantityMinor"): 25})
    tail = _journal(journal)[before:]
    assert [r for r in tail
            if r.get("type") == "PointRevised" and r.get("id") == pt2_id]
    assert not [r for r in tail
                if r.get("type") == "EntityMutated" and r.get("id") == pt2_id]

    sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _components(sdk, "Point", "id", pt2_id) == (25, 0, "orgs")
