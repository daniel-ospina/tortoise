"""The `quantity` value shape (#15910) — an int mantissa, a scale, an explicit unit.

Before this shape existed, `tortoise/pack_values.py` already DECLARED the field
group (``quantityMinor`` + ``quantityExponent`` + ``unit``) but nothing could
validate, refuse or read it — so a connector counting ``orgs`` or ``seats`` had
to store prose. This is the third sibling of ``money`` (#2782) and ``percent``
(#11915), and it exists for the same reason they do: a number is only
interpretable with its reference, and each reference's invariant lives in its
own module.

What is asserted here:

* the SHAPE (``quantity_props`` / ``read_quantity_value``): an int mantissa, a
  bounded scale exponent (0–9), a bare ASCII unit token, and ``verbatim`` only
  as the value's own evidence;
* the GATE at the SDK's one props intake, both directions — a partial value is
  refused at create, and a partial NULL-DELETE is refused at update because the
  merged state would be half a value;
* the shared-evidence rule across THREE shapes now (money/percent/quantity), since
  ``verbatim`` is one property on the carrier;
* the payload walk that makes the journal-first seam non-inert on the Point door;
* the neutral (``None``) ``sourceKind`` registrations the analytic feeds write;
* ``#11822``'s ``latest_readings`` decoding structural values when ``e.value`` is
  absent — and EXCLUDING a superseded reading, so a retirement is not read as a
  second measurement.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.api import EventAPI
from tortoise.goal_judgement import Target, judge_and_record, latest_readings
from tortoise.money import money_props
from tortoise.percent import PercentValueError, percent_props
from tortoise.quantity import (
    QUANTITY_EXPONENT,
    QUANTITY_MINOR,
    QUANTITY_UNIT,
    QUANTITY_VALUE_FIELDS,
    QuantityValueError,
    quantity_props,
    read_quantity_value,
    refuse_malformed_quantity,
    refuse_malformed_quantity_in_payload,
)
from tortoise.sdk import TortoiseSDK
from tortoise.source_credibility import SOURCE_KIND_DEFAULTS, resolve_source_tier


@pytest.fixture
def q_sdk(tmp_path):
    events = tmp_path / "events"
    events.mkdir()
    sdk = TortoiseSDK(
        str(tmp_path / "quantity.db"),
        event_log_path=str(events / "events.jsonl"),
    )
    yield sdk
    sdk.close()


def test_quantity_props_roundtrip_and_bounds():
    props = quantity_props(42, unit="orgs")
    assert props == {QUANTITY_MINOR: 42, QUANTITY_EXPONENT: 0, QUANTITY_UNIT: "orgs"}
    assert read_quantity_value(props) == (42, 0, "orgs")
    assert "verbatim" not in props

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
    with pytest.raises(QuantityValueError):
        quantity_props(42, unit="orgs per\nline")


def test_a_bare_unit_is_metadata_not_a_malformed_quantity():
    """A legacy ``value`` + ``unit`` reading must keep reading.

    ENGAGEMENT is the mantissa or the scale, never the unit alone — otherwise
    every pre-existing measurement carrying a unit string would be refused.
    """
    assert read_quantity_value({"unit": "USD"}) is None
    refuse_malformed_quantity({"unit": "USD"})  # no raise

    with pytest.raises(QuantityValueError):
        refuse_malformed_quantity({QUANTITY_MINOR: 10})  # mantissa, no scale


def test_sdk_props_and_update_refuse_malformed_quantity_and_shared_verbatim(q_sdk):
    ind = q_sdk._create_object("commercial_paying_orgs_total",
                               objectKind="indicator")
    ev = q_sdk._create_event(
        "Paying orgs reading",
        "measurement",
        aboutObject=ind["id"],
        startedAt="2026-12-12T00:00:00Z",
        **quantity_props(15, unit="orgs"),
    )
    assert ev["quantityMinor"] == 15
    assert ev["quantityExponent"] == 0
    assert ev["unit"] == "orgs"

    # Partial group refused at create
    with pytest.raises(QuantityValueError):
        q_sdk._create_event(
            "Broken reading",
            "measurement",
            aboutObject=ind["id"],
            quantityMinor=10,
        )

    # Partial null-delete stripping the unit on update refused
    with pytest.raises(QuantityValueError):
        q_sdk.update_knowledge(ev["id"], unit=None)

    # Shared verbatim across money + quantity refused
    with pytest.raises((PercentValueError, QuantityValueError)):
        q_sdk._create_event(
            "Clashing verbatim",
            "measurement",
            aboutObject=ind["id"],
            **money_props(1900, "USD", minor_unit_exponent=2, verbatim="$19"),
            **quantity_props(1, unit="orgs"),
        )


def test_event_api_payload_walk_refuses_nested_malformed_quantity(tmp_path):
    """The gate is non-inert one nesting level down, on both seam doors.

    ⚠️ ``emit_belief(point=…)`` is refused EARLIER, by the record-shaped-key
    guard — a caller-built record payload is not this door's to build — so the
    nesting this test exercises is ``uses[]``, the other place
    ``EventRecorded`` carries sub-objects. Asserting ``point=`` here would be
    pinning another guard's refusal and would pass for the wrong reason.
    """
    api = EventAPI(str(tmp_path / "events.jsonl"), initiated_by="extractor")
    with pytest.raises(QuantityValueError):
        api._emit("EventRecorded", event={"quantityMinor": 10})
    with pytest.raises(QuantityValueError):
        api.emit_belief(
            "EventRecorded",
            uses=[{"quantityMinor": 10, "unit": "orgs"}],
        )


def test_analytic_source_kinds_registered_neutral():
    for sk in (
        "stripe_account",
        "tortoise_app_db",
        "tortoise_waitlist_db",
        "posthog_project",
        "posthog_insight",
        "posthog_hogql",
        "analytic_snapshot",
    ):
        assert sk in SOURCE_KIND_DEFAULTS
        assert resolve_source_tier(sk) is None


def test_goal_judgement_reads_money_percent_and_quantity_readings(q_sdk):
    # Money reading: $1,250.00 = 125000 minor units at exponent 2 -> 1250.0
    ind_m = q_sdk._create_object("commercial_net_mrr_usd", objectKind="indicator")
    q_sdk._create_event(
        "MRR reading",
        "measurement",
        aboutObject=ind_m["id"],
        startedAt="2026-12-12T00:00:00Z",
        **money_props(125_000, "USD", minor_unit_exponent=2),
    )
    rm = latest_readings(q_sdk, ind_m["id"])
    assert len(rm) == 1 and rm[0].value == pytest.approx(1250.0) and rm[0].unit == "USD"

    # Percent reading: 4250 basis points -> 42.5 (percent)
    ind_p = q_sdk._create_object("product_activated_orgs_7d_rate",
                                 objectKind="indicator")
    q_sdk._create_event(
        "Activation reading",
        "measurement",
        aboutObject=ind_p["id"],
        startedAt="2026-12-12T00:00:00Z",
        **percent_props(4_250),
    )
    rp = latest_readings(q_sdk, ind_p["id"])
    assert len(rp) == 1 and rp[0].value == pytest.approx(42.5) and rp[0].unit == "percent"

    # Quantity reading: 25 orgs at exponent 0 -> 25.0
    ind_q = q_sdk._create_object("commercial_paying_orgs_total",
                                 objectKind="indicator")
    q_sdk._create_event(
        "Paying orgs reading",
        "measurement",
        aboutObject=ind_q["id"],
        startedAt="2026-12-12T00:00:00Z",
        **quantity_props(25, unit="orgs"),
    )
    rq = latest_readings(q_sdk, ind_q["id"])
    assert len(rq) == 1 and rq[0].value == pytest.approx(25.0) and rq[0].unit == "orgs"

    # Fires #11822 judge_and_record cleanly (keyword-only signature, dict return)
    goal = q_sdk._create_object("Reach 20 paying orgs", objectKind="goal",
                                goalState="active")
    target = q_sdk._create_object(
        "Paying orgs >= 20", objectKind="target", comparator=">=", threshold=20.0,
        dwell=1)
    res = judge_and_record(
        q_sdk,
        goal_id=goal["id"],
        indicator_id=ind_q["id"],
        target=Target.from_node(target),
    )
    assert res["judgement"]["state"] == "met"

    # A superseded reading :Event is excluded by latest_readings()
    old_ev = q_sdk._create_event(
        "Stale reading",
        "measurement",
        aboutObject=ind_q["id"],
        startedAt="2026-12-12T00:00:00Z",
        **quantity_props(5, unit="orgs"),
    )
    q_sdk.update_knowledge(old_ev["id"], status="superseded")
    live_rq = latest_readings(q_sdk, ind_q["id"])
    assert all(r.reading_id != old_ev["id"] for r in live_rq)


def test_value_fields_are_declared_for_replay():
    """Every declared quantity field must be replay-declared on the Point lane.

    A value written on a Point replays through the open-set passthrough; without
    the declaration every rebuild logs a FALSE "not declared" drift warning,
    which is exactly the noise that hides a genuine one.
    """
    from tortoise.projection.entities import _EntityHandlers

    for field_name in QUANTITY_VALUE_FIELDS:
        assert field_name in _EntityHandlers._POINT_DECLARED_PROPS


def test_payload_walk_depth_refusal_names_the_shape():
    nested: dict = {}
    cursor = nested
    for _ in range(40):
        cursor["down"] = {}
        cursor = cursor["down"]
    with pytest.raises(QuantityValueError):
        refuse_malformed_quantity_in_payload(nested, door="test")
