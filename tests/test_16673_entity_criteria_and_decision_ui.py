"""#16673 — Wave 3B.1: Entity Criteria (D4 Option A) & Decision UI parity.

Behavioral coverage for:
* existing Goal/Rule entities wired directly as Decision criteria (zero shadow
  `statement` Points),
* `_rank_options` direct-edge interior discovery + confidence propagation,
* `decision_argument_graph` structural edge classification, node roles,
  kind labels, mechanisms and per-node sources,
* bi-directional Goal <-> Decision visibility in `goal_cascade_projection`.
"""
from __future__ import annotations

import contextlib

import pytest


def _count(sdk, label: str) -> int:
    rows = sdk._get_proj().g.ro_query(
        f"MATCH (n:{label}) RETURN count(n)"
    ).result_set
    return int(rows[0][0])


def test_create_decision_nodes_wires_existing_goal_and_rule_as_criteria_without_shadow_points(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.decide_wiring import create_decision_nodes

        goal = sdk.create_entity(
            "object", "Grow enterprise ARR", objectKind="core:goal"
        )["node"]["id"]
        rule = sdk.create_entity(
            "object", "Never break backwards compatibility", objectKind="core:rule"
        )["node"]["id"]
        option = sdk.create_entity(
            "object", "Ship option A", objectKind="WorkItem"
        )["node"]["id"]

        points_before = _count(sdk, "Point")
        objects_before = _count(sdk, "Object")

        id_by_key, option_ids, _statuses = create_decision_nodes(
            sdk,
            {"opt:a": {"id": option}},
            {"crit:goal": {"id": goal}, "crit:rule": {"id": rule}},
            {},
        )

        assert id_by_key["crit:goal"] == goal
        assert id_by_key["crit:rule"] == rule
        assert id_by_key["opt:a"] == option == option_ids["opt:a"]
        assert _count(sdk, "Point") == points_before, (
            "an existing criterion entity must not mint a duplicate shadow statement Point"
        )
        assert _count(sdk, "Object") == objects_before
    finally:
        sdk.close()


def test_write_question_criteria_entities_and_rank_options_direct_edge_propagation(sdk_factory):
    sdk = sdk_factory()
    try:
        # 1. write_question accepts existing criteria entities directly.
        goal = sdk.create_entity(
            "object", "Raise net retention", objectKind="core:goal"
        )["node"]["id"]
        def _non_operator_points() -> int:
            rows = sdk._get_proj().g.ro_query(
                "MATCH (p:Point) WHERE coalesce(p.is_operator, false) = false "
                "RETURN count(p)"
            ).result_set
            return int(rows[0][0])

        points_before = _non_operator_points()
        filed = sdk.write_question(
            ["Ship guided onboarding", "Ship a docs refresh"],
            [],
            0,
            criteria_entities=[goal],
        )
        assert filed["criteria_ids"] == [goal]
        assert _non_operator_points() == points_before, (
            "criteria_entities minted a duplicate shadow statement Point"
        )
        wired = sdk._get_proj().g.ro_query(
            "MATCH (op:Point {is_operator:true})-[:IMPL]->(c:Object {id:$cid}) "
            "RETURN count(op)",
            params={"cid": goal},
        ).result_set
        assert wired[0][0] >= 1, "existing Goal criterion was not wired into the decision"

        # 2. Direct (operator-less) IMPL edges are in the ranking scope, so a
        #    2-hop support chain propagates into the option's confidence.
        opt_a = sdk._create_point("statement", "Option A point", dedup=False)["id"]
        opt_b = sdk._create_point("statement", "Option B point", dedup=False)["id"]
        sdk._set_point_baseline(opt_a, 5.0, 5.0)
        sdk._set_point_baseline(opt_b, 5.0, 5.0)
        decision_id = sdk.create_entity(
            "event", "Pick the rollout path", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("consideredIn", opt_a, decision_id)
        sdk.link_entities("consideredIn", opt_b, decision_id)

        criterion = sdk._create_point("statement", "Direct criterion", dedup=False)["id"]
        supporter = sdk._create_point("statement", "Strong supporter", dedup=False)["id"]
        sdk._set_point_baseline(supporter, 9.0, 1.0)
        sdk.link_entities("IMPL", supporter, criterion, operator=False, direction="->")
        sdk.link_entities("IMPL", criterion, opt_a, operator=False, direction="->")

        ranked = sdk._rank_options(decision_id)
        assert criterion in ranked["scope"], (
            "direct-edge IMPL neighbour missing from the ranking scope"
        )
        by_opt = {row["option_id"]: row["confidence"] for row in ranked["options"]}
        assert by_opt[opt_a] is not None and by_opt[opt_b] is not None
        assert by_opt[opt_a] > by_opt[opt_b], (
            f"direct criterion support did not propagate: {by_opt}"
        )
    finally:
        sdk.close()


def test_decision_argument_graph_structural_edges_roles_kinds_mechanisms_and_sources(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import decision_argument_graph

        goal = sdk.create_entity(
            "object", "Scale enterprise reliability", objectKind="core:goal"
        )["node"]["id"]
        rule = sdk.create_entity(
            "object", "No downtime during rollout", objectKind="core:rule"
        )["node"]["id"]
        requirement = sdk.create_entity(
            "object", "Support SSO admins", objectKind="product-strategy:requirement"
        )["node"]["id"]
        opt_a = sdk.create_entity(
            "object", "Canary rollout", objectKind="core:Project"
        )["node"]["id"]
        opt_b = sdk.create_entity(
            "object", "Big bang rollout", objectKind="core:Project"
        )["node"]["id"]
        decision_id = sdk.create_entity(
            "event", "Pick rollout strategy", eventKind="decision"
        )["node"]["id"]

        sdk.link_entities("consideredIn", opt_a, decision_id)
        sdk.link_entities("consideredIn", opt_b, decision_id)
        # Declared structural/business links: Goal + Requirement + Rule criteria.
        sdk.link_entities("addresses", opt_a, goal, direction="->")
        sdk.link_entities("dependsOn", opt_a, requirement)
        sdk.link_entities("addresses", opt_b, rule, direction="->")

        src = sdk.register_source(
            "https://engineering.example.com/canary-benchmark",
            "document",
            title="Canary benchmark report",
            credibilityTier="T2",
        )
        src_url = src.get("url") or "https://engineering.example.com/canary-benchmark"
        claim = sdk.create_entity(
            "point",
            "Canary rollouts cut customer-visible incidents",
            pointKind="statement",
            status="live",
            extractedFrom=src_url,
        )["node"]["id"]
        sdk._set_point_baseline(claim, 9.0, 1.0)
        sdk.link_entities("supports", claim, opt_a, operator=True, direction="->")

        graph = decision_argument_graph(sdk, decision_id)

        structural_edges = [
            e for e in graph["edges"] if e.get("edge_class") == "structural"
        ]
        addresses_edges = [
            e for e in structural_edges
            if e.get("predicate") == "addresses"
            and {e.get("from_id"), e.get("to_id")} == {opt_a, goal}
        ]
        assert addresses_edges, "Option --addresses--> Goal structural edge missing"
        assert addresses_edges[0]["argument_weight"] == 0.0
        assert addresses_edges[0]["signal_weight"] == 0.0
        assert addresses_edges[0]["display_label"]
        assert any(
            e.get("edge_class") == "structural" and e.get("predicate") == "dependsOn"
            for e in structural_edges
        )
        argument_edges = [e for e in graph["edges"] if e.get("edge_class") == "argument"]
        assert argument_edges and all("argument_weight" in e for e in argument_edges)

        assert any(g["id"] == goal for g in graph["affected_goals"])

        nodes_by_id = {n["id"]: n for n in graph["nodes"]}
        assert nodes_by_id[goal]["role"] == "goal"
        assert nodes_by_id[requirement]["role"] == "criterion"
        assert "requirement" in nodes_by_id[requirement]["kind_label"].lower()
        assert nodes_by_id[rule]["role"] == "criterion"
        assert "rule" in nodes_by_id[rule]["kind_label"].lower()
        assert nodes_by_id[claim]["role"] == "claim"
        assert nodes_by_id[claim]["mechanism"] == "IMPL"

        claim_sources = nodes_by_id[claim]["sources"]
        assert any(
            s.get("url") == src_url or s.get("title") == "Canary benchmark report"
            for s in claim_sources
        ), f"per-node sources missing for claim: {claim_sources}"

        # Every returned node carries the explicit enrichment keys.
        all_nodes = [
            *graph["nodes"],
            *graph["options"],
            *graph["affected_goals"],
            graph["decision"],
        ]
        for node in all_nodes:
            assert node.get("role") in {
                "option", "criterion", "goal", "claim", "decision",
                "considered", "selected", "rejected",
            }
            assert node.get("kind_label")
            assert "mechanism" in node
            assert isinstance(node.get("sources"), list)
        assert graph["decision"]["role"] == "decision"
        assert all(opt.get("node_role") == "option" for opt in graph["options"])
        assert all(
            opt.get("role") in {"considered", "selected", "rejected"}
            for opt in graph["options"]
        )
    finally:
        sdk.close()


def test_goal_cascade_projection_surfaces_structurally_linked_decisions(sdk_factory):
    sdk = sdk_factory()
    try:
        from tortoise.sense_making import (
            decision_argument_graph,
            goal_cascade_projection,
        )

        goal = sdk.create_entity(
            "object", "Zero-downtime releases", objectKind="core:goal"
        )["node"]["id"]
        option = sdk.create_entity(
            "object", "Automated canary gates", objectKind="core:Project"
        )["node"]["id"]
        decision_id = sdk.create_entity(
            "event", "Pick canary controller", eventKind="decision"
        )["node"]["id"]
        sdk.link_entities("addresses", option, goal, direction="->")
        sdk.link_entities("consideredIn", option, decision_id)

        cascade = goal_cascade_projection(sdk, goal, depth=2)
        related = {d["decision_id"]: d for d in cascade["related_decisions"]}
        assert decision_id in related, "Goal cascade never surfaced the linked Decision"
        via = related[decision_id].get("via_entity_ids") or []
        assert goal in via or option in via

        graph = decision_argument_graph(sdk, decision_id)
        assert any(g["id"] == goal for g in graph["affected_goals"])
        assert any(
            e.get("edge_class") == "structural"
            and e.get("predicate") == "addresses"
            and {e.get("from_id"), e.get("to_id")} == {option, goal}
            for e in graph["edges"]
        )

        # A Goal wired directly as an entity criterion also surfaces the Decision
        # on the Goal's cascade (operator shared between Goal and option).
        goal2 = sdk.create_entity(
            "object", "Reduce onboarding friction", objectKind="core:goal"
        )["node"]["id"]
        filed = sdk.write_question(
            ["Guided setup", "Self-serve wizard"],
            [],
            0,
            criteria_entities=[goal2],
        )
        cascade2 = goal_cascade_projection(sdk, goal2, depth=1)
        related2 = {d["decision_id"]: d for d in cascade2["related_decisions"]}
        assert filed["decision_id"] in related2, (
            "Decision using the Goal as a criterion is not surfaced on that Goal"
        )
    finally:
        sdk.close()


def test_record_rank_one_hop_direct_edge_survives_zero_operators_and_matches_label_pairs():
    """#16673 Cycle-2 P2 + P3.

    P2: with zero operator nodes, a menu whose only IMPL/NAND relation is a
    direct operator-less edge must still yield that neighbor (the old early
    returns returned [] before direct-edge discovery).
    P3: a direct edge whose endpoint shares a menu key under a DIFFERENT label
    must not match (labels are part of the node identity).
    """
    from tortoise.sdk import TortoiseSDK

    class _Cur:
        def __init__(self, menu_pairs, direct_rows):
            self.menu_pairs = list(menu_pairs)
            self.direct_rows = list(direct_rows)
            self.rows: list = []
            self.executed: list[str] = []

        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            self.executed.append(norm)
            if "FROM public.node_identity" in norm:
                self.rows = list(self.menu_pairs)
            elif "SELECT DISTINCT src_label, src_key, tgt_label, tgt_key" in norm:
                self.rows = list(self.direct_rows)
            else:
                # Zero operator nodes (and zero operator-shaped direct targets).
                self.rows = []

        def fetchall(self):
            return list(self.rows)

        def close(self):
            return None

    cur = _Cur(
        menu_pairs=[("Point", "opt-key")],
        direct_rows=[
            # Valid direct operator-less IMPL edge: criterion -> menu option.
            ("Point", "criterion-direct", "Point", "opt-key"),
            # Colliding key under a different label — NOT the menu member.
            ("Subject", "opt-key", "Point", "unrelated-wrong-label"),
            ("Point", "unrelated-wrong-label-2", "Object", "opt-key"),
        ],
    )

    class _Stub:
        def _truth_store_source(self):
            return ("pg", ("org-16673", "graph-16673"))

        @contextlib.contextmanager
        def _scoped_pg_record(self, org_id):
            assert org_id == "org-16673"
            yield (None, cur)

    got = TortoiseSDK._record_rank_one_hop(_Stub(), ["opt-key"])

    assert got == ["criterion-direct"], (
        f"direct operator-less neighbor missing or wrong-label leaked: {got}"
    )
    # The zero-operator arm really was exercised (P2 precondition).
    assert any(
        "SELECT DISTINCT src_key FROM public.relation" in q
        for q in cur.executed
    )


def test_nonexistent_entity_ids_fail_closed_with_value_error(sdk_factory):
    """#16673 review P1: dangling existing-entity ids are refused, never wired."""
    sdk = sdk_factory()
    try:
        from tortoise.decide_wiring import create_decision_nodes

        missing = "does-not-exist-criterion-entity"

        with pytest.raises(ValueError, match="do not exist"):
            sdk.write_question(
                ["Option A", "Option B"], [], 0, criteria_entities=[missing])

        with pytest.raises(ValueError, match="do not exist"):
            sdk.write_question(
                ["Option A", "Option B"], [{"id": missing}], 0)

        with pytest.raises(ValueError, match="does not exist"):
            create_decision_nodes(
                sdk,
                {"opt:a": "Option A"},
                {"crit:missing": {"id": missing}},
                {},
            )
    finally:
        sdk.close()
