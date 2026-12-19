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
from tortoise.planning_cycles import (
    effective_window_for_entity,
    planning_cycle_link_advisory,
    temporal_drift_advisory,
)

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


def test_nested_planning_cycles_preserve_containment_orientation(sdk_factory):
    """Nested cycles (e.g. Q1 inside FY) never invert parent and child."""
    sdk = sdk_factory()
    try:
        fy = sdk.create_entity(
            "object", "FY2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-12-31",
        )["node"]
        q1 = sdk.create_entity(
            "object", "Q1 2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-03-31",
        )["node"]
        q2 = sdk.create_entity(
            "object", "Q2 2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-04-01", validTo="2026-06-30",
        )["node"]
        q5 = sdk.create_entity(
            "object", "Q1 2027",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01", validTo="2027-03-31",
        )["node"]

        # Parent hasPart child: in-bounds child produces no drift, and parent
        # never resolves the child as its parent cycle.
        res_has_part = sdk.link_entities("hasPart", fy["id"], q1["id"])
        assert res_has_part.get("created") is True
        assert _drift_advisories(res_has_part) == []
        assert effective_window_for_entity(sdk, q1["id"])["cycleId"] == fy["id"]
        assert effective_window_for_entity(sdk, fy["id"])["cycleId"] is None

        # Out-of-bounds nested child via hasPart reports drift on the child
        # against the parent cycle.
        res_drift_hp = sdk.link_entities("hasPart", fy["id"], q5["id"])
        assert res_drift_hp.get("created") is True
        hp_advisories = _drift_advisories(res_drift_hp)
        assert len(hp_advisories) == 1
        assert hp_advisories[0]["entity_id"] == q5["id"]
        assert hp_advisories[0]["cycle_id"] == fy["id"]

        # Reverse-orientation containment (`partOf`, e.g. legacy/direct edges):
        # child -[:partOf]-> parent must never invert parent and child.
        sdk._get_proj().g._query(
            "MATCH (c:Object {id: $cid}), (p:Object {id: $pid}) "
            "CREATE (c)-[:partOf]->(p)",
            params={"cid": q2["id"], "pid": fy["id"]},
        )
        assert planning_cycle_link_advisory(
            sdk, q2["id"], fy["id"], relation="partOf") == {}
        assert effective_window_for_entity(sdk, q2["id"])["cycleId"] == fy["id"]
        assert effective_window_for_entity(sdk, fy["id"])["cycleId"] is None

        part_of_drift = _drift_advisories(
            planning_cycle_link_advisory(
                sdk, q5["id"], fy["id"], relation="partOf")
        )
        assert len(part_of_drift) == 1
        assert part_of_drift[0]["entity_id"] == q5["id"]
        assert part_of_drift[0]["cycle_id"] == fy["id"]
    finally:
        sdk.close()


def test_normalized_relation_spelling_and_record_fallback_and_bound_orderability(sdk_factory):
    """Canonicalized spelling (HASPART), record-only fallback, and bound edge cases."""
    sdk = sdk_factory()
    try:
        cycle = sdk.create_entity(
            "object", "FY2026",
            objectKind="product-strategy:planningCycle",
            validFrom="2026-01-01", validTo="2026-12-31",
        )["node"]
        goal = sdk.create_entity(
            "object", "Late launch", objectKind="core:goal",
            validFrom="2026-06-01", validTo="2027-02-01",
        )["node"]

        # Re-spelled containment relation still triggers the drift advisory.
        res = sdk.link_entities("HASPART", cycle["id"], goal["id"])
        assert res.get("created") is True
        assert res["edge"]["relation"] == "hasPart"
        assert len(_drift_advisories(res)) == 1
    finally:
        sdk.close()

    # Bool bounds are non-orderable (never coerced to epoch 1.0), and zone-less
    # ISO datetimes anchor to UTC so they match date-only cycle bounds regardless
    # of host timezone.
    assert temporal_drift_advisory(
        {"validFrom": True},
        {"validFrom": "2026-01-01", "validTo": "2026-12-31"},
    ) is None
    assert temporal_drift_advisory(
        {"validFrom": "2026-01-01T00:00:00", "validTo": "2026-12-31T00:00:00"},
        {"validFrom": "2026-01-01", "validTo": "2026-12-31"},
    ) is None

    # Cache-evicted / record-only write: _get_entity returns {}, truth store
    # serves properties via _lookup_nodes_in_record, and caller-facing
    # get_entity is never invoked mid-write.
    class _RecordOnlySdk:
        def _endpoint_kind_map(self, ids):
            return {nid: (None, None) for nid in ids}

        def _get_entity(self, _nid):
            return {}

        def _lookup_nodes_in_record(self, ids):
            store = {
                "cyc-1": (
                    "Object",
                    {
                        "id": "cyc-1",
                        "name": "FY2026",
                        "kind": "planningCycle",
                        "validFrom": "2026-01-01",
                        "validTo": "2026-12-31",
                    },
                ),
                "goal-1": (
                    "Object",
                    {
                        "id": "goal-1",
                        "name": "Late launch",
                        "objectKind": "core:goal",
                        "validFrom": "2026-06-01",
                        "validTo": "2027-02-01",
                    },
                ),
            }
            return {nid: store[nid] for nid in ids if nid in store}

        def get_entity(self, _nid):
            raise AssertionError("caller-facing get_entity must not be called mid-write")

    payload = planning_cycle_link_advisory(
        _RecordOnlySdk(), "cyc-1", "goal-1", relation="hasPart")
    advisories = _drift_advisories(payload)
    assert len(advisories) == 1
    assert advisories[0]["entity_id"] == "goal-1"
    assert advisories[0]["cycle_id"] == "cyc-1"
