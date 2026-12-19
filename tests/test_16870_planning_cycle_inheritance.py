"""#16870 — optional ``product-strategy:planningCycle`` container and temporal inheritance.

Behavior-level coverage:
1. The shipped product-strategy pack loads ``planningCycle`` with a valid SKOS
   hierarchy and declares containment so linked entities can attach to it.
2. An entity linked to a cycle inherits the cycle's ``validFrom``/``validTo``
   when it omits its own bounds (including a single bound).
3. A linked entity with an in-bounds explicit override keeps its own bounds
   with no temporal drift advisory.
4. A linked entity whose explicit override extends outside its cycle keeps the
   override AND surfaces a non-blocking ``temporal_drift`` advisory.
"""
from __future__ import annotations

from pathlib import Path

from tortoise.ids import deterministic_concept_id
from tortoise.pack_registry import PackRegistry
from tortoise.planning_cycles import effective_window_for_entity

PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"


def _drift_advisories(result: dict) -> list[dict]:
    return [
        note for note in (result.get("advisories") or [])
        if note.get("code") == "temporal_drift"
    ]


def test_pack_manifest_loads_planning_cycle_with_valid_skos_hierarchy():
    registry = PackRegistry(PACKS_DIR)
    assert registry.load_all() == 7
    assert registry.errors == {}
    assert registry.unresolved_refs == {}

    ps = registry.get_pack("product-strategy")
    assert "planningCycle" in ps.object_kinds
    assert "planningCycle" in ps.kind_defs
    assert any(
        row.get("predicate") == "hasPart"
        and row.get("fromKind") == "product-strategy:planningCycle"
        and row.get("toKind") == "Object"
        for row in ps.relations
    ), "planningCycle must declare containment so a cycle can group goals/plans/budgets"

    cache = registry.concept_cache
    concept_id = deterministic_concept_id(
        "core:objectTypes", "product-strategy:planningCycle")
    record = cache.get_concept(concept_id)
    assert record is not None
    assert record.scheme_slug == "core:objectTypes"
    assert record.pref_label == "Planning Cycle"
    assert deterministic_concept_id(
        "core:objectTypes", "core:Object") in cache.broader_parents(concept_id)
    assert registry.effective_altitude("product-strategy:planningCycle") == "execution"


def test_linked_entity_inherits_cycle_dates_by_default(sdk_factory):
    sdk = sdk_factory()
    try:
        cycle = sdk.create_entity(
            "object", "FY2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-12-31",
        )["node"]
        goal = sdk.create_entity(
            "object", "Q3 roadmap", objectKind="core:goal")["node"]
        partial = sdk.create_entity(
            "object", "H2 initiative", objectKind="core:goal",
            validFrom="2026-07-01",
        )["node"]

        result = sdk.link_entities("hasPart", cycle["id"], goal["id"])
        assert result.get("created") is True
        assert _drift_advisories(result) == []

        window = effective_window_for_entity(sdk, goal["id"])
        assert window["cycleId"] == cycle["id"]
        assert (window["validFrom"], window["validTo"]) == (
            "2026-01-01", "2026-12-31")
        assert window["inherited"] == {"validFrom": True, "validTo": True}
        assert window["advisories"] == []

        # Bound-by-bound inheritance: a stated start stays, the missing end
        # inherits from the same single-source-of-truth cycle window.
        sdk.link_entities("hasPart", cycle["id"], partial["id"])
        partial_window = effective_window_for_entity(sdk, partial["id"])
        assert (partial_window["validFrom"], partial_window["validTo"]) == (
            "2026-07-01", "2026-12-31")
        assert partial_window["inherited"] == {
            "validFrom": False, "validTo": True}
    finally:
        sdk.close()


def test_in_bounds_override_is_kept_without_drift_advisory(sdk_factory):
    sdk = sdk_factory()
    try:
        cycle = sdk.create_entity(
            "object", "FY2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-12-31",
        )["node"]
        goal = sdk.create_entity(
            "object", "Q3 roadmap", objectKind="core:goal",
            validFrom="2026-04-01", validTo="2026-09-30",
        )["node"]

        result = sdk.link_entities("hasPart", cycle["id"], goal["id"])
        assert result.get("created") is True
        assert _drift_advisories(result) == []

        window = effective_window_for_entity(sdk, goal["id"])
        assert (window["validFrom"], window["validTo"]) == (
            "2026-04-01", "2026-09-30")
        assert window["inherited"] == {"validFrom": False, "validTo": False}
        assert window["advisories"] == []
    finally:
        sdk.close()


def test_out_of_bounds_override_keeps_dates_and_surfaces_temporal_drift_advisory(sdk_factory):
    sdk = sdk_factory()
    try:
        cycle = sdk.create_entity(
            "object", "FY2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-12-31",
        )["node"]
        goal = sdk.create_entity(
            "object", "Extended roadmap", objectKind="core:goal",
            validFrom="2025-12-01", validTo="2027-03-31",
        )["node"]

        result = sdk.link_entities("hasPart", cycle["id"], goal["id"])
        assert result.get("created") is True, "the advisory must not block the link"
        advisories = _drift_advisories(result)
        assert len(advisories) == 1
        advisory = advisories[0]
        assert advisory["advisory"] is True
        assert advisory["entity_id"] == goal["id"]
        assert advisory["cycle_id"] == cycle["id"]
        message = advisory["message"]
        assert "2025-12-01" in message and "2026-01-01" in message
        assert "2027-03-31" in message and "2026-12-31" in message
        assert "FY2026" in message and "Extended roadmap" in message
        assert [m["bound"] for m in advisory["mismatches"]] == ["start", "end"]

        window = effective_window_for_entity(sdk, goal["id"])
        assert (window["validFrom"], window["validTo"]) == (
            "2025-12-01", "2027-03-31")
        assert window["inherited"] == {"validFrom": False, "validTo": False}
        assert _drift_advisories(window)
    finally:
        sdk.close()
