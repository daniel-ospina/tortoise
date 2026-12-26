"""#17439 — `dependsOn` (`coherence <-`) between `core:WorkItem` nodes.

Work breakdown prerequisite DAGs (for example W1–W8) need
`core:WorkItem -> core:WorkItem` declared for `dependsOn` in `CORE_RELATIONS`,
so the canonical prerequisite predicate binds on every graph (core-only
included) and inherits down SKOS `BROADER` to WorkItem pack subtypes. This
file also pins the behaviours the new pair must NOT disturb: the inverse
spelling `serves` gains no WorkItem pair, and the write planner still refuses
`dependsOn` when it is the inverse spelling of a stated `serves`.
"""
from __future__ import annotations

from tortoise.kind_pair_binding import kind_pair_verdict
from tortoise.pack_registry import CORE_RELATIONS, PackRegistry, default_packs_dir
from tortoise.pack_state import set_graph_packs
from tortoise.relation_guards import ACCEPT, relation_pair_verdict
from tortoise.relation_write import plan_relation_edges
from tortoise.sdk import TortoiseSDK


def _registry() -> PackRegistry:
    reg = PackRegistry(default_packs_dir())
    assert reg.load_all() == 9
    assert reg.errors == {}
    return reg


def test_core_relations_declare_workitem_dependson_validator_and_subtypes():
    reg = _registry()
    rows = [
        r for r in CORE_RELATIONS
        if r.get("predicate") == "dependsOn"
        and r.get("fromKind") == "core:WorkItem"
        and r.get("toKind") == "core:WorkItem"
    ]
    assert len(rows) == 1, "expected exactly one core WorkItem -> WorkItem dependsOn row"
    assert rows[0].get("mechanism") == "coherence"
    assert rows[0].get("semantics") == "dependsOn"

    # Core-only graph (no expansion pack installed): a core rule binds, and
    # WorkItem subtypes inherit through SKOS BROADER.
    for fk, tk, bound in (
        ("core:WorkItem", "core:WorkItem", frozenset()),
        ("WorkItem", "WorkItem", frozenset()),
        ("dev:issue", "dev:issue", frozenset({"dev"})),
        ("pm:card", "pm:issue", frozenset({"pm"})),
    ):
        verdict = kind_pair_verdict(
            predicate="dependsOn",
            from_kind=fk,
            to_kind=tk,
            bound_ns=bound,
            registry=reg,
        )
        assert verdict.verdict == "ok", (fk, tk, verdict)

    accepted = relation_pair_verdict(
        "dependsOn", "core:WorkItem", "core:WorkItem",
        from_label="Object", to_label="Object",
    )
    assert accepted.outcome == ACCEPT, accepted.payload

    # The sibling shape that has no declared dependsOn pair stays refused.
    bad = kind_pair_verdict(
        predicate="dependsOn",
        from_kind="dev:epic",
        to_kind="dev:issue",
        registry=reg,
    )
    assert bad.verdict == "mismatch"

    # The inverse spelling `serves` did NOT gain WorkItem -> WorkItem.
    serves = kind_pair_verdict(
        predicate="serves",
        from_kind="core:WorkItem",
        to_kind="core:WorkItem",
        registry=reg,
    )
    assert serves.verdict == "mismatch"


def test_workitem_prerequisite_dag_writes_coherence_operator_without_refusal(tmp_path):
    sdk = TortoiseSDK(
        str(tmp_path / "workitem_depends.db"),
        event_log_path=str(tmp_path / "events.jsonl"),
    )
    try:
        set_graph_packs(sdk, packs=[])  # core-only graph
        w1 = sdk.create_entity("object", "W1", objectKind="core:WorkItem")["node"]["id"]
        w2 = sdk.create_entity("object", "W2", objectKind="core:WorkItem")["node"]["id"]
        w3 = sdk.create_entity("object", "W3", objectKind="core:WorkItem")["node"]["id"]

        dep = sdk.link_entities("dependsOn", w3, w2)
        assert dep["is_operator"] is True
        assert dep["op_type"] == "coherence"
        assert dep["label"] == "dependsOn"
        assert dep["direction"] == "<-"
        assert sdk.link_entities("dependsOn", w2, w1)["id"]

        rows = sdk._get_proj().g.ro_query(
            "MATCH (a)-[:INPUT {idx: 0}]->(op:Point {is_operator: true})"
            "-[:IMPL {idx: 1}]->(b) "
            "WHERE a.id = $a AND b.id = $b "
            "RETURN op.op_type, op.label, op.direction",
            params={"a": w3, "b": w2},
        ).result_set
        assert rows == [["coherence", "dependsOn", "<-"]]
    finally:
        sdk.close()


def test_mcp_tortoise_link_entities_workitem_depends_on(tmp_path, monkeypatch):
    from tortoise import mcp_server as mcp

    monkeypatch.setenv("TORTOISE_API_KEY", "")
    token = mcp._transport_mode.set("stdio")
    sdk = TortoiseSDK(
        str(tmp_path / "mcp_workitem.db"),
        event_log_path=str(tmp_path / "events.jsonl"),
    )
    try:
        monkeypatch.setattr(mcp, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp, "_maybe_onboarding_auto_complete", lambda **kw: None)
        set_graph_packs(sdk, packs=[])
        w2 = sdk.create_entity("object", "W2 MCP", objectKind="core:WorkItem")["node"]["id"]
        w3 = sdk.create_entity("object", "W3 MCP", objectKind="core:WorkItem")["node"]["id"]
        res = mcp.tortoise_link_entities(relation="dependsOn", from_id=w3, to_id=w2)
        assert isinstance(res, dict) and "error" not in res, res
        assert res.get("op_type") == "coherence"
        assert res.get("direction") == "<-"
    finally:
        mcp._transport_mode.reset(token)
        sdk.close()


def test_dependson_inverse_spelling_of_stated_serves_still_refused():
    idx = {
        "W1": [("id-w1", "core:WorkItem")],
        "W2": [("id-w2", "core:WorkItem")],
    }
    edges, drops = plan_relation_edges(
        [
            {"src": "W2", "dst": "W1", "predicate": "dependsOn"},
            {"src": "W1", "dst": "W2", "predicate": "serves"},
        ],
        idx,
    )
    assert [(e.predicate, e.label, e.direction) for e in edges] == [
        ("coherence", "serves", "->")
    ], edges
    assert [d.predicate for d in drops] == ["dependsOn"]
    assert "INVERSE SPELLING" in drops[0].reason, drops[0].reason
