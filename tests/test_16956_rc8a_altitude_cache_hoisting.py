"""RC8A (#16956): concept caches are hoisted out of per-Object altitude lookup.

Observation resolves SKOS altitude for every live Object. The taxonomy revision
check must happen once per operation, not once per Object, while a taxonomy
write between operations stays visible to the next one.
"""
from __future__ import annotations

import json
from typing import Any

from tortoise.memory_consolidation import (
    _load_graph_snapshot,
    _load_reconciliation_anchors,
    measure_spine_connectedness,
)

_MIXED_KINDS = (
    "product-strategy:feature",  # spine
    "dev:issue",                 # ops
    "core:goal",                 # spine
    "core:Project",              # execution
    "custom:widget",             # unknown runtime kind; not spine until taxonomy says so
)


class _RecordingGraph:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.queries: list[str] = []

    def ro_query(self, cypher: str, *args: Any, **kwargs: Any) -> Any:
        self.queries.append(str(cypher))
        return self._inner.ro_query(cypher, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _seed_synthetic_graph(sdk: Any, n: int) -> None:
    """Mixed-kind Objects, two claims (one linked) and one IMPL operator bridge."""
    proj = sdk._get_proj()
    rows = [
        {
            "id": f"obj_{i}",
            "name": f"Object {i}",
            "kind": _MIXED_KINDS[i % len(_MIXED_KINDS)],
        }
        for i in range(n)
    ]
    proj.g.query(
        "UNWIND $rows AS row CREATE (o:Object {id: row.id, name: row.name, "
        "objectKind: row.kind, status: 'live'})",
        params={"rows": rows},
    )
    proj.g.query(
        "MATCH (a:Object {id:'obj_0'}) "
        "CREATE (p:Point {id:'claim_0', content:'Linked claim', "
        "pointKind:'statement', status:'live'})-[:aboutObject]->(a) "
        "CREATE (p2:Point {id:'claim_1', content:'Unlinked claim', "
        "pointKind:'statement', status:'live'})"
    )
    proj.g.query(
        "MATCH (a:Object {id:'obj_0'}), (b:Object {id:'obj_2'}) "
        "CREATE (op:Point {id:'op_0', is_operator:true, op_type:'IMPL', "
        "direction:'->', status:'live'}) "
        "CREATE (op)-[:IMPL {idx:0}]->(a) CREATE (op)-[:IMPL {idx:1}]->(b)"
    )


def _record_queries(monkeypatch: Any, proj: Any) -> _RecordingGraph:
    recorder = _RecordingGraph(proj.g)
    monkeypatch.setattr(proj, "g", recorder)
    return recorder


def test_measure_spine_connectedness_query_budget_constant_across_object_counts(
    sdk_factory, monkeypatch
):
    counts: dict[int, tuple[int, int]] = {}
    results: dict[int, dict[str, Any]] = {}
    for n in (5, 25):
        sdk = sdk_factory()
        try:
            _seed_synthetic_graph(sdk, n)
            proj = sdk._get_proj()
            proj._topic_snapshot = None
            rec = _record_queries(monkeypatch, proj)
            result = measure_spine_connectedness(sdk)
            cold = len(rec.queries)
            rec.queries.clear()
            result_warm = measure_spine_connectedness(sdk)
            warm = len(rec.queries)
            assert result_warm == result
            counts[n] = (cold, warm)
            results[n] = result
        finally:
            sdk.close()

    assert counts[5] == counts[25], counts
    assert counts[25][0] <= 12, counts
    assert counts[25][1] <= 8, counts
    assert results[5]["spine_node_count"] == 2
    assert results[5]["spine_edge_count"] == 1
    assert results[25]["spine_node_count"] == 10
    assert results[5]["total_claims"] == 2
    assert results[5]["linked_claims"] == 1


def test_measure_spine_connectedness_result_identical_with_claims_and_operators(sdk_factory):
    sdk = sdk_factory()
    try:
        _seed_synthetic_graph(sdk, 5)
        result = measure_spine_connectedness(sdk)
        expected = {
            "spine_node_count": 2,
            "spine_edge_count": 1,
            "component_count": 1,
            "largest_component_size": 2,
            "largest_component_ratio": 1.0,
            "isolated_spine_count": 0,
            "total_claims": 2,
            "linked_claims": 1,
            "linked_claim_ratio": 0.5,
        }
        assert json.dumps(result, sort_keys=True) == json.dumps(expected, sort_keys=True)
    finally:
        sdk.close()


def test_measure_spine_connectedness_observes_later_taxonomy_write(sdk_factory):
    sdk = sdk_factory()
    try:
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (o:Object {id:'widget_1', name:'Widget', "
            "objectKind:'custom:widget', status:'live'})"
        )
        assert measure_spine_connectedness(sdk)["spine_node_count"] == 0
        proj.g.query(
            "MERGE (s:ConceptScheme {id:'cs_object_types', "
            "slug:'core:objectTypes', role:'kind'}) "
            "SET s.governanceMode='open', s.title='Object Types' "
            "CREATE (c:Concept {id:'cpt_widget', schemeId:'cs_object_types', "
            "schemeRole:'kind', slug:'custom:widget', prefLabel:'Widget', "
            "status:'live', origin:'runtime', "
            "behaviorJson:'{\"altitude\":\"spine\"}'}) "
            "MERGE (m:Meta {key:'skos_revision'}) SET m.token='rev-1'"
        )
        assert measure_spine_connectedness(sdk)["spine_node_count"] == 1
    finally:
        sdk.close()


def test_load_graph_snapshot_and_anchor_query_budgets_constant_across_counts(
    sdk_factory, monkeypatch
):
    snapshot_counts: dict[int, tuple[int, int]] = {}
    anchor_counts: dict[int, tuple[int, int]] = {}
    for n in (5, 25):
        sdk = sdk_factory()
        try:
            _seed_synthetic_graph(sdk, n)
            proj = sdk._get_proj()
            proj.g.query(
                "UNWIND $rows AS row MATCH (o:Object {id: row.oid}) "
                "CREATE (p:Point {id: row.pid, content: 'Anchor claim', "
                "pointKind: 'statement', status: 'live'})-[:aboutObject]->(o)",
                params={"rows": [
                    {"pid": f"ap_{i}", "oid": f"obj_{i}"} for i in range(n)
                ]},
            )
            proj._topic_snapshot = None
            rec = _record_queries(monkeypatch, proj)

            objs, claims, pairs, neighbors = _load_graph_snapshot(sdk, max_nodes=100)
            snap_cold = len(rec.queries)
            rec.queries.clear()
            objs_warm, claims_warm, pairs_warm, neighbors_warm = _load_graph_snapshot(
                sdk, max_nodes=100
            )
            snap_warm = len(rec.queries)
            assert objs_warm == objs and claims_warm == claims
            assert pairs_warm == pairs and neighbors_warm == neighbors
            alts = {o["id"]: o["altitude"] for o in objs}
            assert alts["obj_0"] == "spine"
            assert alts["obj_1"] == "ops"
            assert alts["obj_2"] == "spine"
            assert alts["obj_3"] == "execution"
            assert alts["obj_4"] is None
            snapshot_counts[n] = (snap_cold, snap_warm)

            anchor_ids = [f"ap_{i}" for i in range(n)]
            proj._topic_snapshot = None
            rec.queries.clear()
            anchors, anchor_meta = _load_reconciliation_anchors(proj, anchor_ids)
            anchor_cold = len(rec.queries)
            rec.queries.clear()
            anchors_warm, anchor_meta_warm = _load_reconciliation_anchors(proj, anchor_ids)
            anchor_warm = len(rec.queries)
            assert anchors_warm == anchors and anchor_meta_warm == anchor_meta
            assert len(anchor_meta) == n
            assert anchor_meta["obj_0"]["is_spine"] is True
            assert anchor_meta["obj_1"]["is_spine"] is False
            assert anchor_meta["obj_2"]["is_spine"] is True
            assert anchor_meta["obj_4"]["is_spine"] is False
            anchor_counts[n] = (anchor_cold, anchor_warm)
        finally:
            sdk.close()

    assert snapshot_counts[5] == snapshot_counts[25], snapshot_counts
    assert snapshot_counts[25][0] <= 12, snapshot_counts
    assert snapshot_counts[25][1] <= 8, snapshot_counts
    assert anchor_counts[5] == anchor_counts[25], anchor_counts
    assert anchor_counts[25][0] <= 8, anchor_counts
    assert anchor_counts[25][1] <= 4, anchor_counts
