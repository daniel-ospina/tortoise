"""#17153 PR 1 behavioral, visibility, route, and EXPLAIN tests for work_cascade_projection:
- group_by="owner" roots, lazy expansion, Mode 1 / Mode 2 parity, same-owner nesting dedup,
  cross-owner nesting preservation, delegated AI agents, and Unassigned tray
- temporal schedule resolution (validFrom/validTo, Event startedAt/endedAt, never createdAt),
  planning-cycle / sprint inheritance (direct + operator-mediated, both directions),
  UTC date-only boundary handling, and non-blocking outside_planning_cycle drift advisories
- direct and operator-mediated coherence blocks / dependsOn dependencies with normalization
- view="timeline" (sorted scheduled items, collapsed unscheduled tray, planning_cycles,
  dependencies, Focus Bar slicing, empty-graph fast path, HTTP route)
- FalkorDB EXPLAIN check confirming 0 All Node Scan and 0 Node By Label Scan on pinned helpers
"""
from __future__ import annotations

import contextlib
import os
import re
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.sense_making as sm
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import (
    SenseMakingNotFoundError,
    _batch_owner_work_children,
    _build_relation_catalog,
    _build_work_schedule,
    _collect_delegated_agents_for_owners,
    _collect_planning_cycles_for_entities,
    _collect_work_dependencies,
    _concept_caches_for_proj,
    _focus_filter_allowed_ids,
    _parse_temporal_bound,
    _safe_registry,
    focus_bar_options,
    goal_cascade_projection,
    work_cascade_projection,
)


def _write_cypher(sdk: TortoiseSDK, cypher: str, params: dict | None = None):
    return methodcaller("query", cypher, params=params)(sdk._get_proj().g)


class _NoWriteDoorGraph:
    def __init__(self, inner):
        self._inner = inner

    def query(self, cypher, *a, **kw):
        raise AssertionError(f"work_cascade_projection used write door: {str(cypher)[:80]}")

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _ExplainCapturingGraph:
    def __init__(self, inner):
        self._inner = inner
        self.queries: list[tuple[str, dict | None]] = []

    def ro_query(self, cypher, params=None):
        self.queries.append((str(cypher), params))
        return self._inner.ro_query(cypher, params=params)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)
        self.allowed_ids = None

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def test_parse_temporal_bound_and_schedule_contract():
    start_dt = _parse_temporal_bound("2027-01-01", is_end=False)
    end_dt = _parse_temporal_bound("2027-03-31", is_end=True)
    same_day_ts = _parse_temporal_bound("2027-03-31T18:30:00Z", is_end=True)
    assert start_dt is not None and start_dt.hour == 0 and start_dt.minute == 0
    assert end_dt is not None and end_dt.hour == 23 and end_dt.minute == 59
    assert same_day_ts is not None and same_day_ts <= end_dt
    assert _parse_temporal_bound("", is_end=False) is None
    assert _parse_temporal_bound("not-a-date", is_end=True) is None

    cycle = {
        "id": "cyc_q1",
        "title": "Q1 2027",
        "kind": "product-strategy:planningCycle",
        "kind_label": "Planning Cycle",
        "valid_from": "2027-01-01",
        "valid_to": "2027-03-31",
    }

    # Same-day UTC timestamp on final day must NOT emit drift
    in_bounds = _build_work_schedule(
        {"validFrom": "2027-01-01T09:00:00Z", "validTo": "2027-03-31T23:00:00Z"},
        ["Object"],
        planning_cycle=cycle,
    )
    assert in_bounds["source"] == "explicit"
    assert in_bounds["is_scheduled"] is True
    assert in_bounds["drift_advisory"] is None

    # Earlier start and later end both emit non-blocking drift advisory
    drifted = _build_work_schedule(
        {"validFrom": "2026-12-20", "validTo": "2027-04-10"},
        ["Object"],
        planning_cycle=cycle,
    )
    assert drifted["drift_advisory"] is not None
    assert drifted["drift_advisory"]["code"] == "outside_planning_cycle"
    assert "starts before" in drifted["drift_advisory"]["message"]
    assert "ends after" in drifted["drift_advisory"]["message"]

    # Inherited cycle window when own dates absent
    inherited = _build_work_schedule(
        {"createdAt": "2026-12-25T00:00:00Z"},
        ["Object"],
        planning_cycle=cycle,
    )
    assert inherited["source"] == "cycle_inherited"
    assert inherited["valid_from"] == "2027-01-01"
    assert inherited["valid_to"] == "2027-03-31"
    assert inherited["is_scheduled"] is True
    assert inherited["drift_advisory"] is None

    # Never borrow createdAt
    unsched = _build_work_schedule({"createdAt": "2026-12-25T00:00:00Z"}, ["Object"])
    assert unsched["source"] == "unscheduled"
    assert unsched["valid_from"] is None
    assert unsched["valid_to"] is None
    assert unsched["is_scheduled"] is False

    # Event uses startedAt / endedAt
    ev_sched = _build_work_schedule(
        {"startedAt": "2027-02-01", "endedAt": "2027-02-15"},
        ["Event"],
    )
    assert ev_sched["source"] == "explicit"
    assert ev_sched["valid_from"] == "2027-02-01"
    assert ev_sched["valid_to"] == "2027-02-15"


def test_empty_graph_and_invalid_params(sdk_factory):
    sdk = sdk_factory()
    try:
        with pytest.raises(ValueError, match="group_by"):
            work_cascade_projection(sdk, group_by="bogus")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="view"):
            work_cascade_projection(sdk, view="bogus")  # type: ignore[arg-type]

        empty_owner = work_cascade_projection(sdk, group_by="owner")
        assert empty_owner["mode"] == "roots"
        assert empty_owner["view"] == "cascade"
        assert empty_owner["group_by"] == "owner"
        assert empty_owner["groups"] == []
        assert empty_owner["unlinked"]["label"] == "Unassigned / No owner"
        assert empty_owner["dependencies"] == []

        empty_tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        assert empty_tl["mode"] == "timeline"
        assert empty_tl["view"] == "timeline"
        assert empty_tl["items"] == []
        assert empty_tl["total_scheduled"] == 0
        assert empty_tl["unscheduled"]["label"] == "Unscheduled / No target date"
        assert empty_tl["unscheduled"]["collapsed_by_default"] is True
        assert empty_tl["planning_cycles"] == []
        assert empty_tl["dependencies"] == []
    finally:
        sdk.close()


def test_owner_grouping_agents_nesting_parity_and_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        orig_g = sdk._get_proj().g
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        bob = sdk.create_entity("subject", "Bob", subjectKind="role")["node"]["id"]
        idle_subject = sdk.create_entity("subject", "Unused Team", subjectKind="team")["node"]["id"]
        agent_qa = sdk.create_entity("subject", "QA Agent", subjectKind="agent")["node"]["id"]
        sdk.link_entities("reportsTo", agent_qa, alice)

        prod_a = sdk.create_entity("object", "Product Alpha", objectKind="product-strategy:product")["node"]["id"]
        prod_child = sdk.create_entity("object", "Product Child", objectKind="product-strategy:product")["node"]["id"]
        epic_alice = sdk.create_entity("object", "Onboarding Overhaul", objectKind="dev:epic")["node"]["id"]
        sub_same_owner = sdk.create_entity("object", "Copy Polish", objectKind="dev:issue")["node"]["id"]
        sub_cross_owner = sdk.create_entity("object", "API Validation", objectKind="dev:issue")["node"]["id"]
        sub_unowned = sdk.create_entity("object", "Telemetry Hook", objectKind="dev:issue")["node"]["id"]
        done_parent = sdk.create_entity(
            "object", "Old Sprint Epic", objectKind="dev:epic", isClosed=True
        )["node"]["id"]
        active_under_done = sdk.create_entity(
            "object", "Follow-up Bug", objectKind="dev:issue"
        )["node"]["id"]
        unassigned = sdk.create_entity("object", "Orphan Cleanup", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("ownedBy", epic_alice, alice)
        sdk.link_entities("ownedBy", sub_same_owner, alice)
        sdk.link_entities("ownedBy", sub_cross_owner, bob)
        sdk.link_entities("ownedBy", done_parent, alice)
        sdk.link_entities("ownedBy", active_under_done, alice)

        sdk.link_entities("hasPart", epic_alice, sub_same_owner)
        sdk.link_entities("hasPart", epic_alice, sub_cross_owner)
        sdk.link_entities("hasPart", epic_alice, sub_unowned)
        sdk.link_entities("hasPart", done_parent, active_under_done)
        sdk.link_entities("related", epic_alice, prod_a)
        sdk.link_entities("related", sub_same_owner, prod_child)

        sdk._get_proj().g = _NoWriteDoorGraph(orig_g)
        try:
            top = work_cascade_projection(sdk, group_by="owner")
            assert top["mode"] == "roots"
            assert top["view"] == "cascade"
            assert top["unlinked"]["label"] == "Unassigned / No owner"
            group_ids = [g["id"] for g in top["groups"]]
            assert alice in group_ids
            assert bob in group_ids
            assert idle_subject not in group_ids

            alice_grp = next(g for g in top["groups"] if g["id"] == alice)
            bob_grp = next(g for g in top["groups"] if g["id"] == bob)
            assert alice_grp["is_agent"] is False
            assert [a["id"] for a in alice_grp["delegated_agents"]] == [agent_qa]
            # epic_alice + active_under_done (sub_same_owner is deduped because epic_alice is visible)
            assert alice_grp["child_count"] == 2
            assert bob_grp["child_count"] == 1  # sub_cross_owner preserved under Bob

            # Unassigned tray holds only truly unowned top-level work (not sub_unowned nested under epic_alice)
            unlinked_ids = [u["id"] for u in top["unlinked"]["items"]]
            assert unlinked_ids == [unassigned]

            # Mode 1 vs Mode 2 parity for Alice and Bob
            alice_children = work_cascade_projection(sdk, group_by="owner", parent_id=alice)
            assert alice_children["parent"]["child_count"] == alice_grp["child_count"]
            assert alice_children["parent"]["work_progress"] == alice_grp["work_progress"]
            assert sorted(i["id"] for i in alice_children["items"]) == sorted(
                [epic_alice, active_under_done]
            )
            assert [a["id"] for a in alice_children["parent"]["delegated_agents"]] == [agent_qa]

            bob_children = work_cascade_projection(sdk, group_by="owner", parent_id=bob)
            assert bob_children["parent"]["child_count"] == bob_grp["child_count"]
            assert [i["id"] for i in bob_children["items"]] == [sub_cross_owner]

            # When include_completed=True, done_parent becomes visible and dedupes active_under_done
            top_with_done = work_cascade_projection(
                sdk, group_by="owner", lifecycle="include_completed"
            )
            alice_with_done = next(g for g in top_with_done["groups"] if g["id"] == alice)
            alice_kids_done = work_cascade_projection(
                sdk, group_by="owner", parent_id=alice, lifecycle="include_completed"
            )
            assert alice_with_done["child_count"] == alice_kids_done["parent"]["child_count"] == 2
            assert sorted(i["id"] for i in alice_kids_done["items"]) == sorted(
                [epic_alice, done_parent]
            )

            # Focus Bar slicing
            by_prod = work_cascade_projection(sdk, group_by="owner", product=prod_a)
            assert [g["id"] for g in by_prod["groups"]] == [alice]
            assert by_prod["groups"][0]["child_count"] == 1

            # Focus matching a nested child must not be hidden by its same-owner parent or leak parent to Unassigned
            by_child_prod = work_cascade_projection(sdk, group_by="owner", product=prod_child)
            assert [g["id"] for g in by_child_prod["groups"]] == [alice]
            assert by_child_prod["groups"][0]["child_count"] == 1
            assert epic_alice not in [u["id"] for u in by_child_prod["unlinked"]["items"]]
            child_mode = work_cascade_projection(
                sdk, group_by="owner", parent_id=alice, product=prod_child
            )
            assert [i["id"] for i in child_mode["items"]] == [sub_same_owner]
            assert child_mode["parent"]["child_count"] == 1

            # Visibility fail-closed: hide Bob, QA Agent, and active_under_done
            hidden = work_cascade_projection(
                sdk,
                group_by="owner",
                visibility=_DenySetPolicy({bob, agent_qa, active_under_done}),
            )
            assert [g["id"] for g in hidden["groups"]] == [alice]
            assert hidden["groups"][0]["delegated_agents"] == []
            assert hidden["groups"][0]["child_count"] == 1
        finally:
            sdk._get_proj().g = orig_g
    finally:
        sdk.close()


def test_timeline_planning_cycles_drift_dependencies_and_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        orig_g = sdk._get_proj().g
        goal = sdk.create_entity("object", "Faster Onboarding", objectKind="core:goal")["node"]["id"]
        owner_s = sdk.create_entity("subject", "Maya", subjectKind="role")["node"]["id"]
        cycle_q1 = sdk.create_entity(
            "object",
            "Q1 2027 Plan",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01",
            validTo="2027-03-31",
        )["node"]["id"]
        sprint_1 = sdk.create_entity(
            "object",
            "Sprint 1",
            objectKind="pm:sprint",
            validFrom="2027-01-04",
            validTo="2027-01-18",
        )["node"]["id"]

        w_inherited = sdk.create_entity("object", "Auth Spike", objectKind="dev:epic")["node"]["id"]
        w_drift = sdk.create_entity(
            "object",
            "Billing Migration",
            objectKind="dev:epic",
            validFrom="2026-12-20",
            validTo="2027-04-15",
        )["node"]["id"]
        w_sprint = sdk.create_entity("object", "CLI Polish", objectKind="dev:issue")["node"]["id"]
        w_unsched = sdk.create_entity("object", "Open Exploration", objectKind="dev:issue")["node"]["id"]
        w_hidden_blocker = sdk.create_entity(
            "object",
            "Secret Legal Review",
            objectKind="dev:issue",
            validFrom="2027-01-10",
            validTo="2027-01-20",
        )["node"]["id"]
        w_nested_inh = sdk.create_entity(
            "object", "Nested Under Inherited", objectKind="dev:issue"
        )["node"]["id"]
        w_related = sdk.create_entity(
            "object", "Related Not Contained", objectKind="dev:issue"
        )["node"]["id"]
        w_sprint_card = sdk.create_entity(
            "object", "Sprint Assigned Card", objectKind="dev:issue"
        )["node"]["id"]
        w_sprint_parent = sdk.create_entity(
            "object", "Sprint Parent Epic", objectKind="dev:epic"
        )["node"]["id"]

        # Containment links inherit the cycle; related and inverted hasPart must NOT.
        sdk.link_entities("addresses", w_inherited, goal, direction="->")
        sdk.link_entities("ownedBy", w_inherited, owner_s)
        sdk.link_entities("hasPart", cycle_q1, w_inherited)
        sdk.link_entities("hasPart", w_inherited, w_nested_inh)
        sdk.link_entities("related", w_related, cycle_q1)
        _write_cypher(
            sdk,
            "MATCH (w:Object {id: $w}), (c:Object {id: $c}), (s:Object {id: $s}) "
            "CREATE (w)-[:hasPart]->(c), (w)-[:hasPart]->(s)",
            {"w": w_related, "c": cycle_q1, "s": sprint_1},
        )
        sdk.link_entities("hasPart", cycle_q1, w_drift)
        sdk.link_entities("partOfSprint", sprint_1, w_sprint)
        sdk.link_entities("partOfSprint", sprint_1, w_sprint_card)
        sdk.link_entities("hasPart", w_sprint_parent, w_sprint_card)
        sdk.link_entities("hasPart", w_sprint_parent, w_related)
        sdk.link_entities("blocks", w_unsched, cycle_q1)

        # Dependencies: direct blocks + operator-mediated coherence blocks + operator-mediated dependsOn
        sdk.link_entities("blocks", w_inherited, w_drift)
        op_dep = sdk.link_entities(
            "blocks", w_inherited, w_sprint, operator=True, label="blocks"
        )["id"]
        op_depends = "op_depends_17153"
        _write_cypher(
            sdk,
            "MATCH (a:Object {id: $a}), (b:Object {id: $b}) "
            "CREATE (op:Point {id: $op, is_operator: true, op_type: 'coherence', "
            "label: 'dependsOn', direction: '->', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op)-[:INPUT {idx: 1, label: 'dependsOn', direction: '->'}]->(b)",
            {"a": w_sprint, "b": w_drift, "op": op_depends},
        )
        sdk.link_entities("blocks", w_hidden_blocker, w_sprint)

        sdk._get_proj().g = _NoWriteDoorGraph(orig_g)
        try:
            tl = work_cascade_projection(
                sdk,
                group_by="goal",
                view="timeline",
                limit=10,
                unlinked_limit=10,
            )
            assert tl["mode"] == "timeline"
            assert tl["view"] == "timeline"
            assert tl["unscheduled"]["collapsed_by_default"] is True
            assert tl["unscheduled"]["label"] == "Unscheduled / No target date"

            sched_by_id = {item["id"]: item for item in tl["items"]}
            unsched_by_id = {item["id"]: item for item in tl["unscheduled"]["items"]}
            assert w_inherited in sched_by_id
            assert w_drift in sched_by_id
            assert w_sprint in sched_by_id
            # Planning-cycle containers live only in planning_cycles, never as work bars
            assert sprint_1 not in sched_by_id
            assert sprint_1 not in unsched_by_id
            assert tl["total_scheduled"] == 5
            assert w_unsched in unsched_by_id
            assert unsched_by_id[w_unsched]["schedule"]["source"] == "unscheduled"
            assert unsched_by_id[w_unsched]["schedule"]["planning_cycle"] is None
            assert unsched_by_id[w_related]["schedule"]["source"] == "unscheduled"
            assert unsched_by_id[w_related]["schedule"]["planning_cycle"] is None
            # Nested descendants inherit the goal grouping transitively in the timeline
            assert unsched_by_id[w_nested_inh]["parent_groups"][0]["id"] == goal

            # Sorting by valid_from ascending
            sched_order = [item["id"] for item in tl["items"]]
            assert sched_order.index(w_drift) < sched_order.index(w_inherited) < sched_order.index(w_sprint)

            assert sched_by_id[w_inherited]["schedule"]["source"] == "cycle_inherited"
            assert sched_by_id[w_inherited]["schedule"]["valid_from"] == "2027-01-01"
            assert sched_by_id[w_inherited]["parent_groups"][0]["id"] == goal
            assert sched_by_id[w_inherited]["owners"][0]["id"] == owner_s

            assert sched_by_id[w_drift]["schedule"]["drift_advisory"] is not None
            assert sched_by_id[w_drift]["schedule"]["drift_advisory"]["advisory"] is True
            assert sched_by_id[w_drift]["schedule"]["drift_advisory"]["cycle_id"] == cycle_q1
            assert sched_by_id[w_sprint]["schedule"]["planning_cycle"]["id"] == sprint_1
            # A planning-cycle container is not a work child of its assigned card
            assert sched_by_id[w_sprint_card]["child_count"] == 0
            assert sched_by_id[w_sprint_card]["has_children"] is False
            tl_mode1 = work_cascade_projection(
                sdk, group_by="goal", view="timeline", parent_id=w_sprint_card
            )
            assert tl_mode1["items"] == []
            assert tl_mode1["parent"]["child_count"] == 0
            tl_parent_mode1 = work_cascade_projection(
                sdk, group_by="goal", view="timeline", parent_id=w_sprint_parent
            )
            tl_parent_by_id = {i["id"]: i for i in tl_parent_mode1["items"]}
            assert set(tl_parent_by_id) == {w_sprint_card, w_related}
            assert tl_parent_by_id[w_sprint_card]["child_count"] == 0
            assert tl_parent_by_id[w_sprint_card]["has_children"] is False
            assert tl_parent_by_id[w_related]["child_count"] == 0
            assert tl_parent_by_id[w_related]["has_children"] is False
            tl_related_mode1 = work_cascade_projection(
                sdk, group_by="goal", view="timeline", parent_id=w_related
            )
            assert tl_related_mode1["items"] == []
            assert tl_related_mode1["parent"]["child_count"] == 0
            cas_related_mode1 = work_cascade_projection(
                sdk, group_by="goal", view="cascade", parent_id=w_related
            )
            assert [i["id"] for i in cas_related_mode1["items"]] == [sprint_1]

            # Planning cycles list contains both Q1 and Sprint 1
            cyc_ids = {c["id"] for c in tl["planning_cycles"]}
            assert cycle_q1 in cyc_ids and sprint_1 in cyc_ids

            # Dependency direction follows the stored coherence direction:
            # blocks edges here carry `<-` (second input is prerequisite);
            # the hand-written dependsOn op carries `->` (first input is prerequisite).
            dep_keys = {(d["blocker_id"], d["blocked_id"], d["predicate"]) for d in tl["dependencies"]}
            assert (w_drift, w_inherited, "blocks") in dep_keys
            assert (w_sprint, w_inherited, "blocks") in dep_keys
            assert (w_sprint, w_drift, "dependsOn") in dep_keys
            assert (w_sprint, w_hidden_blocker, "blocks") in dep_keys

            # Visibility fail-closed: hide w_hidden_blocker and operator op_dep
            tl_vis = work_cascade_projection(
                sdk,
                group_by="goal",
                view="timeline",
                visibility=_DenySetPolicy({w_hidden_blocker, op_dep}),
            )
            vis_dep_keys = {(d["blocker_id"], d["blocked_id"], d["predicate"]) for d in tl_vis["dependencies"]}
            assert (w_drift, w_inherited, "blocks") in vis_dep_keys
            assert (w_sprint, w_drift, "dependsOn") in vis_dep_keys
            assert (w_sprint, w_hidden_blocker, "blocks") not in vis_dep_keys
            assert (w_sprint, w_inherited, "blocks") not in vis_dep_keys

            # Pagination on scheduled items and unscheduled tray
            paged = work_cascade_projection(
                sdk, group_by="goal", view="timeline", limit=1, offset=0
            )
            assert len(paged["items"]) == 1
            assert paged["total_scheduled"] == tl["total_scheduled"]
            assert paged["has_more"] is True
        finally:
            sdk._get_proj().g = orig_g
    finally:
        sdk.close()


def _explain_unwind_arms(orig_g, queries: list[tuple[str, dict | None]]) -> int:
    checked = 0
    for q, params in queries:
        if "UNWIND " not in q:
            continue
        for arm in re.split(r"\s+UNION(?:\s+ALL)?\s+", q):
            arm_s = arm.strip()
            if "UNWIND " not in arm_s:
                continue
            plan = [str(line).strip() for line in orig_g.explain(arm_s, params=params)]
            assert not any("All Node Scan" in line for line in plan), (
                f"All Node Scan in:\n{arm_s}\nPLAN: {plan}"
            )
            assert not any("Node By Label Scan" in line for line in plan), (
                f"Node By Label Scan in:\n{arm_s}\nPLAN: {plan}"
            )
            assert any("Node By Index Scan" in line for line in plan), (
                f"Expected Node By Index Scan in:\n{arm_s}\nPLAN: {plan}"
            )
            checked += 1
    return checked


def _assert_no_subject_label_scan(orig_g, queries: list[tuple[str, dict | None]]) -> int:
    checked = 0
    for q, params in queries:
        for arm in re.split(r"\s+UNION(?:\s+ALL)?\s+", q):
            arm_s = arm.strip()
            if not arm_s:
                continue
            plan_lines = [line.strip() for line in str(orig_g.explain(arm_s, params=params)).splitlines()]
            if "RETURN 1 LIMIT 1" not in arm_s:
                assert not any("All Node Scan" in line for line in plan_lines), (
                    f"All Node Scan in:\n{arm_s}\nPLAN: {plan_lines}"
                )
            assert not any("Node By Label Scan" in line and ":Subject" in line for line in plan_lines), (
                f"Subject Node By Label Scan in:\n{arm_s}\nPLAN: {plan_lines}"
            )
            checked += 1
    return checked


def test_explain_no_full_scans_on_new_pinned_helpers(sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        agent = sdk.create_entity("subject", "Helper Agent", subjectKind="agent")["node"]["id"]
        cyc = sdk.create_entity(
            "object",
            "H1 Plan",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01",
            validTo="2027-06-30",
        )["node"]["id"]
        w1 = sdk.create_entity("object", "Task One", objectKind="dev:issue")["node"]["id"]
        w2 = sdk.create_entity("object", "Task Two", objectKind="dev:issue")["node"]["id"]
        sdk.link_entities("reportsTo", agent, alice)
        sdk.link_entities("ownedBy", w1, alice)
        sdk.link_entities("hasPart", cyc, w1)
        sdk.link_entities("blocks", w1, w2)

        proj = sdk._get_proj()
        orig_g = proj.g
        capture = _ExplainCapturingGraph(orig_g)
        registry = _safe_registry()
        caches = _concept_caches_for_proj(proj, registry)
        meta_cache: dict[tuple[str, str], dict] = {}
        catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)

        _collect_planning_cycles_for_entities(
            capture, [w1, w2], caches=caches, registry=registry, meta_cache=meta_cache, visibility=None
        )
        _collect_work_dependencies(capture, [w1, w2], visibility=None)
        _collect_delegated_agents_for_owners(
            capture, [alice], caches=caches, registry=registry, meta_cache=meta_cache, include_drafts=False, visibility=None
        )
        _batch_owner_work_children(
            capture, [alice], registry=registry, caches=caches, meta_cache=meta_cache, catalog=catalog, visibility=None
        )

        # Arm-by-arm FalkorDB EXPLAIN must positively assert Node By Index Scan on every UNWIND arm
        helper_arms = _explain_unwind_arms(orig_g, capture.queries)
        assert helper_arms >= 8

        # Full group_by="owner" cascade & timeline (excluding shared focus_bar_options census)
        # must have zero :Subject Node By Label Scan plans regardless of Cypher variable name.
        monkeypatch.setattr(sm, "focus_bar_options", lambda *a, **kw: sm._empty_focus_options())
        owner_capture = _ExplainCapturingGraph(orig_g)
        focus_capture = _ExplainCapturingGraph(orig_g)
        proj.g = owner_capture
        try:
            owner_res = work_cascade_projection(sdk, group_by="owner")
            assert [g["id"] for g in owner_res["groups"]] == [alice]
            tl_res = work_cascade_projection(sdk, group_by="owner", view="timeline")
            assert [i["id"] for i in tl_res["items"]] == [w1]
            _focus_filter_allowed_ids(focus_capture, owner=alice, visibility=None)
        finally:
            proj.g = orig_g

        non_focus_arms = _assert_no_subject_label_scan(orig_g, owner_capture.queries)
        assert non_focus_arms >= 10
        proj_arms = _explain_unwind_arms(orig_g, [*owner_capture.queries, *focus_capture.queries])
        assert proj_arms >= 10
    finally:
        sdk.close()


def test_r1_operator_visibility_non_id_and_unidentified(sdk_factory):
    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        agent = sdk.create_entity("subject", "Bot", subjectKind="agent")["node"]["id"]
        w1 = sdk.create_entity("object", "Task A", objectKind="dev:issue")["node"]["id"]
        w2 = sdk.create_entity("object", "Task B", objectKind="dev:issue")["node"]["id"]
        cyc = sdk.create_entity(
            "object",
            "Q1 Cycle",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01",
            validTo="2027-03-31",
        )["node"]["id"]

        # Create operators keyed only by eventId, only by url, and with no identity at all
        _write_cypher(
            sdk,
            "MATCH (a:Object {id: $a}), (b:Object {id: $b}), (s:Subject {id: $s}), "
            "(ag:Subject {id: $ag}), (c:Object {id: $c}) "
            "CREATE (op_ev:Point {eventId: 'hidden_dep_ev', is_operator: true, op_type: 'coherence', "
            "label: 'blocks', direction: '->', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op_ev)-[:INPUT {idx: 1, label: 'blocks', direction: '->'}]->(b) "
            "CREATE (op_url:Point {url: 'https://example.test/op-url', is_operator: true, op_type: 'coherence', "
            "label: 'blocks', direction: '->', status: 'live'}) "
            "CREATE (b)-[:INPUT {idx: 0}]->(op_url)-[:INPUT {idx: 1, label: 'blocks', direction: '->'}]->(a) "
            "CREATE (op_none:Point {is_operator: true, op_type: 'coherence', "
            "label: 'dependsOn', direction: '->', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op_none)-[:INPUT {idx: 1, label: 'dependsOn', direction: '->'}]->(b) "
            "CREATE (op_cyc:Point {eventId: 'hidden_cyc_ev', is_operator: true, op_type: 'coherence', "
            "label: 'hasPart', direction: '->', status: 'live'}) "
            "CREATE (c)-[:INPUT {idx: 0}]->(op_cyc)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(a) "
            "CREATE (op_own:Point {url: 'https://example.test/op-own', is_operator: true, op_type: 'coherence', "
            "label: 'ownedBy', direction: '->', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op_own)-[:INPUT {idx: 1, label: 'ownedBy', direction: '->'}]->(s) "
            "CREATE (op_del:Point {eventId: 'hidden_del_ev', is_operator: true, op_type: 'coherence', "
            "label: 'reportsTo', direction: '->', status: 'live'}) "
            "CREATE (ag)-[:INPUT {idx: 0}]->(op_del)-[:INPUT {idx: 1, label: 'reportsTo', direction: '->'}]->(s)",
            {"a": w1, "b": w2, "s": alice, "ag": agent, "c": cyc},
        )

        # Unfiltered read keeps identified operators with canonical operator_id
        deps_all = _collect_work_dependencies(sdk._get_proj().g, [w1, w2], visibility=None)
        by_key = {(d["blocker_id"], d["blocked_id"], d["predicate"]): d for d in deps_all}
        assert by_key[(w1, w2, "blocks")]["operator_id"] == "hidden_dep_ev"
        assert by_key[(w2, w1, "blocks")]["operator_id"] == "https://example.test/op-url"
        tl_all = work_cascade_projection(sdk, group_by="owner", view="timeline", visibility=None)
        assert any(
            i["id"] == w1 and i["schedule"]["source"] == "cycle_inherited"
            for i in tl_all["items"]
        )

        # Visibility policy hiding eventId/url operators must drop ALL of them AND the unidentified operator
        policy = _DenySetPolicy({"hidden_dep_ev", "https://example.test/op-url", "hidden_cyc_ev", "https://example.test/op-own", "hidden_del_ev"})
        deps_vis = _collect_work_dependencies(sdk._get_proj().g, [w1, w2], visibility=policy)
        assert deps_vis == []

        tl_vis = work_cascade_projection(sdk, group_by="owner", view="timeline", visibility=policy)
        assert tl_vis["items"] == []
        assert {i["id"] for i in tl_vis["unscheduled"]["items"]} == {w1, w2}
        assert tl_vis["dependencies"] == []

        owner_vis = work_cascade_projection(sdk, group_by="owner", visibility=policy)
        assert owner_vis["groups"] == []
        assert {i["id"] for i in owner_vis["unlinked"]["items"]} == {w1, w2}

        proj = sdk._get_proj()
        registry = _safe_registry()
        caches = _concept_caches_for_proj(proj, registry)
        agents_vis = _collect_delegated_agents_for_owners(
            proj.g, [alice], caches=caches, registry=registry, meta_cache={}, include_drafts=False, visibility=policy
        )
        assert agents_vis == {}
        # Admitting alice and hiding only hidden_own url also blocks Mode 1 _batch_owner_work_children
        meta_cache: dict[tuple[str, str], dict] = {}
        catalog = _build_relation_catalog(registry, caches=caches, meta_cache=meta_cache)
        owned_vis = _batch_owner_work_children(
            proj.g, [alice], registry=registry, caches=caches, meta_cache=meta_cache, catalog=catalog, visibility=policy
        )
        assert owned_vis[alice] == []
    finally:
        sdk.close()


def test_dependency_mutual_and_padded_neutral_direction(sdk_factory):
    sdk = sdk_factory()
    try:
        a = sdk.create_entity("object", "Item A", objectKind="dev:issue")["node"]["id"]
        b = sdk.create_entity("object", "Item B", objectKind="dev:issue")["node"]["id"]
        c = sdk.create_entity("object", "Item C", objectKind="dev:issue")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (a:Object {id: $a}), (b:Object {id: $b}), (c:Object {id: $c}) "
            "CREATE (op_m:Point {id: 'op_mutual_dep', is_operator: true, op_type: 'coherence', "
            "label: 'dependsOn', direction: '<->', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op_m)-[:INPUT {idx: 1, label: 'dependsOn', direction: '<->'}]->(b) "
            "CREATE (op_n:Point {id: 'op_neutral_dep', is_operator: true, op_type: 'coherence', "
            "label: 'blocks', direction: ' - ', status: 'live'}) "
            "CREATE (a)-[:INPUT {idx: 0}]->(op_n)-[:INPUT {idx: 1, label: 'blocks', direction: ' - '}]->(c)",
            {"a": a, "b": b, "c": c},
        )
        deps = _collect_work_dependencies(sdk._get_proj().g, [a, b, c], visibility=None)
        keys = {(d["blocker_id"], d["blocked_id"], d["predicate"]) for d in deps}
        assert (a, b, "dependsOn") in keys
        assert (b, a, "dependsOn") in keys
        assert not any(c in (d["blocker_id"], d["blocked_id"]) for d in deps)

        # Padded neutral direction is also ignored for delegated agents
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        bot = sdk.create_entity("subject", "Bot", subjectKind="agent")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (bot:Subject {id: $bot}), (alice:Subject {id: $alice}) "
            "CREATE (bot)-[:reportsTo {direction: ' - '}]->(alice)",
            {"bot": bot, "alice": alice},
        )
        proj = sdk._get_proj()
        registry = _safe_registry()
        caches = _concept_caches_for_proj(proj, registry)
        delegated = _collect_delegated_agents_for_owners(
            proj.g,
            [alice],
            caches=caches,
            registry=registry,
            meta_cache={},
            include_drafts=False,
            visibility=None,
        )
        assert delegated == {}
    finally:
        sdk.close()


def test_owner_subject_lifecycle_consistent_and_no_unassigned_leak(sdk_factory):
    sdk = sdk_factory()
    try:
        closed = sdk.create_entity(
            "subject", "Former Owner", subjectKind="role", isClosed=True
        )["node"]["id"]
        draft = sdk.create_entity(
            "subject", "Draft Owner", subjectKind="role", status="draft"
        )["node"]["id"]
        active = sdk.create_entity("subject", "Active Owner", subjectKind="role")["node"]["id"]
        w_closed = sdk.create_entity("object", "Closed Owned", objectKind="dev:issue")["node"]["id"]
        w_draft = sdk.create_entity("object", "Draft Owned", objectKind="dev:issue")["node"]["id"]
        w_active = sdk.create_entity("object", "Active Owned", objectKind="dev:issue")["node"]["id"]
        sdk.link_entities("ownedBy", w_closed, closed)
        sdk.link_entities("ownedBy", w_draft, draft)
        sdk.link_entities("ownedBy", w_active, active)

        top = work_cascade_projection(sdk, group_by="owner")
        assert [g["id"] for g in top["groups"]] == [active]
        unlinked_ids = {u["id"] for u in top["unlinked"]["items"]}
        assert w_closed not in unlinked_ids and w_draft not in unlinked_ids

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        by_id = {
            item["id"]: item
            for item in [*tl["items"], *tl["unscheduled"]["items"]]
        }
        assert by_id[w_closed]["parent_groups"] == []
        assert by_id[w_draft]["parent_groups"] == []
        assert by_id[w_active]["parent_groups"][0]["id"] == active

        with pytest.raises(SenseMakingNotFoundError):
            work_cascade_projection(sdk, group_by="owner", parent_id=closed)

        top_c = work_cascade_projection(sdk, group_by="owner", include_completed=True)
        assert [g["id"] for g in top_c["groups"]] == [active]
        tl_c = work_cascade_projection(
            sdk, group_by="owner", view="timeline", include_completed=True
        )
        by_id_c = {
            item["id"]: item
            for item in [*tl_c["items"], *tl_c["unscheduled"]["items"]]
        }
        assert by_id_c[w_closed]["parent_groups"] == []
        with pytest.raises(SenseMakingNotFoundError):
            work_cascade_projection(
                sdk, group_by="owner", parent_id=closed, include_completed=True
            )

        # Terminal owners stay hidden even when completed work is included
        top_completed = work_cascade_projection(
            sdk, group_by="owner", lifecycle="include_completed"
        )
        assert [g["id"] for g in top_completed["groups"]] == [active]

        # A closed ownership operator grants nothing on any surface (consistent unowned)
        ghost = sdk.create_entity("subject", "Ghost Owner", subjectKind="role")["node"]["id"]
        w_ghost = sdk.create_entity("object", "Ghost Owned", objectKind="dev:issue")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (w:Object {id: $w}), (s:Subject {id: $s}) "
            "CREATE (op:Point {id: 'op_closed_owner', is_operator: true, op_type: 'coherence', "
            "label: 'ownedBy', direction: '->', status: 'live', isClosed: true}) "
            "CREATE (w)-[:INPUT {idx: 0}]->(op)-[:INPUT {idx: 1, label: 'ownedBy', direction: '->'}]->(s)",
            {"w": w_ghost, "s": ghost},
        )
        top_closed_op = work_cascade_projection(sdk, group_by="owner")
        assert ghost not in [g["id"] for g in top_closed_op["groups"]]
        assert w_ghost in {u["id"] for u in top_closed_op["unlinked"]["items"]}
        tl_closed_op = work_cascade_projection(sdk, group_by="owner", view="timeline")
        ghost_item = next(
            item
            for item in [*tl_closed_op["items"], *tl_closed_op["unscheduled"]["items"]]
            if item["id"] == w_ghost
        )
        assert ghost_item["owners"] == []
        assert ghost_item["parent_groups"] == []
    finally:
        sdk.close()


def test_cycle_operator_semantics_legacy_sprint_and_inverted_rejection(sdk_factory):
    sdk = sdk_factory()
    try:
        sprint = sdk.create_entity(
            "object",
            "Legacy Sprint",
            objectKind="pm:sprint",
            validFrom="2027-02-01",
            validTo="2027-02-14",
        )["node"]["id"]
        cycle = sdk.create_entity(
            "object",
            "Custom Cycle",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-02-01",
            validTo="2027-03-31",
        )["node"]["id"]
        card_legacy = sdk.create_entity("object", "Legacy Sprint Card", objectKind="pm:card")["node"]["id"]
        w_inv_hp = sdk.create_entity("object", "Inverted HasPart Work", objectKind="dev:issue")["node"]["id"]
        w_inv_custom = sdk.create_entity("object", "Inverted Custom Work", objectKind="dev:issue")["node"]["id"]
        w_inv_partof = sdk.create_entity("object", "Inverted PartOf Work", objectKind="dev:issue")["node"]["id"]

        # Declared pm:sprint -> pm:card partOfSprint operator with legacy absent semantics still inherits.
        sp_op = sdk.link_entities("partOfSprint", sprint, card_legacy, operator=True)
        _write_cypher(
            sdk,
            "MATCH (op:Point {id: $oid}) REMOVE op.semantics",
            {"oid": sp_op["id"]},
        )

        # Inverted containment operators must NOT attach a cycle (#16870).
        _write_cypher(
            sdk,
            "MATCH (c:Object {id: $c}), (wh:Object {id: $wh}), (wc:Object {id: $wc}), (wp:Object {id: $wp}) "
            "CREATE (op1:Point {id: 'op_inv_hp', is_operator: true, op_type: 'coherence', "
            "label: 'hasPart', semantics: 'hasPart', direction: '->', status: 'live'}) "
            "CREATE (wh)-[:INPUT {idx: 0}]->(op1)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c) "
            "CREATE (op2:Point {id: 'op_inv_custom', is_operator: true, op_type: 'coherence', "
            "label: 'includesGoal', semantics: 'hasPart', direction: '<-', status: 'live'}) "
            "CREATE (wc)-[:INPUT {idx: 0}]->(op2)-[:INPUT {idx: 1, label: 'includesGoal', direction: '<-', semantics: 'hasPart'}]->(c) "
            "CREATE (op3:Point {id: 'op_inv_partof', is_operator: true, op_type: 'coherence', "
            "label: 'partOf', semantics: 'hasPart', direction: '->', status: 'live'}) "
            "CREATE (c)-[:INPUT {idx: 0}]->(op3)-[:INPUT {idx: 1, label: 'partOf', direction: '->'}]->(wp)",
            {"c": cycle, "wh": w_inv_hp, "wc": w_inv_custom, "wp": w_inv_partof},
        )

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        sched = {i["id"]: i for i in tl["items"]}
        unsched = {i["id"]: i for i in tl["unscheduled"]["items"]}

        assert sched[card_legacy]["schedule"]["source"] == "cycle_inherited"
        assert sched[card_legacy]["schedule"]["planning_cycle"]["id"] == sprint
        for wid in (w_inv_hp, w_inv_custom, w_inv_partof):
            assert wid in unsched
            assert unsched[wid]["schedule"]["planning_cycle"] is None
    finally:
        sdk.close()


def test_r5_same_owner_focus_dedup_preserves_deep_branch(sdk_factory):
    sdk = sdk_factory()
    try:
        owner = sdk.create_entity("subject", "Deep Owner", subjectKind="role")["node"]["id"]
        prod_p = sdk.create_entity("object", "Focus P", objectKind="product-strategy:product")["node"]["id"]
        a = sdk.create_entity("object", "Alpha Epic", objectKind="dev:epic")["node"]["id"]
        b = sdk.create_entity("object", "Beta Story", objectKind="dev:issue")["node"]["id"]
        c = sdk.create_entity("object", "Gamma Task", objectKind="dev:issue")["node"]["id"]

        for w in (a, b, c):
            sdk.link_entities("ownedBy", w, owner)
        sdk.link_entities("hasPart", a, b)
        sdk.link_entities("hasPart", b, c)
        sdk.link_entities("related", owner, prod_p)
        sdk.link_entities("related", c, prod_p)

        top = work_cascade_projection(sdk, group_by="owner", product=prod_p)
        assert [g["id"] for g in top["groups"]] == [owner]
        assert top["groups"][0]["child_count"] == 2

        exp_owner = work_cascade_projection(sdk, group_by="owner", parent_id=owner, product=prod_p)
        by_id = {i["id"]: i for i in exp_owner["items"]}
        assert set(by_id) == {a, b}
        assert by_id[a]["child_count"] == 0
        assert by_id[b]["child_count"] == 1

        exp_a = work_cascade_projection(sdk, group_by="owner", parent_id=a, product=prod_p)
        assert exp_a["items"] == []
        exp_b = work_cascade_projection(sdk, group_by="owner", parent_id=b, product=prod_p)
        assert [i["id"] for i in exp_b["items"]] == [c]
    finally:
        sdk.close()


def test_r6_timeline_owner_owned_sprint_and_part_of_sprint_cascade_orientation(sdk_factory):
    sdk = sdk_factory()
    try:
        owner = sdk.create_entity("subject", "Sprint Owner", subjectKind="role")["node"]["id"]
        sprint = sdk.create_entity(
            "object",
            "A Sprint",
            objectKind="pm:sprint",
            validFrom="2027-03-01",
            validTo="2027-03-14",
        )["node"]["id"]
        card = sdk.create_entity("object", "Z Card", objectKind="pm:card")["node"]["id"]
        sdk.link_entities("ownedBy", sprint, owner)
        sdk.link_entities("ownedBy", card, owner)
        sp_op = sdk.link_entities("partOfSprint", sprint, card, operator=True)

        # R6 P1: timeline owner expansion must keep owned card visible after sprint is excluded
        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        tl_card = next(i for i in tl["items"] if i["id"] == card)
        assert [g["id"] for g in tl_card["parent_groups"]] == [owner]
        exp_tl_owner = work_cascade_projection(
            sdk, group_by="owner", view="timeline", parent_id=owner
        )
        assert [i["id"] for i in exp_tl_owner["items"]] == [card]
        assert exp_tl_owner["parent"]["work_progress"]["total"] == 1

        # R6 P2: partOfSprint resolves sprint -> card only (no synthetic reverse child)
        exp_sprint = work_cascade_projection(sdk, parent_id=sprint)
        assert [i["id"] for i in exp_sprint["items"]] == [card]
        exp_card = work_cascade_projection(sdk, parent_id=card)
        assert exp_card["items"] == []

        # Legacy absent op.semantics preserves outgoing sprint -> card without reverse traversal
        _write_cypher(
            sdk,
            "MATCH (op:Point {id: $oid}) REMOVE op.semantics",
            {"oid": sp_op["id"]},
        )
        exp_sprint_legacy = work_cascade_projection(sdk, parent_id=sprint)
        assert [i["id"] for i in exp_sprint_legacy["items"]] == [card]
        exp_card_legacy = work_cascade_projection(sdk, parent_id=card)
        assert exp_card_legacy["items"] == []

        # R7 P2: goal_cascade_projection must not traverse partOfSprint into sprints or unrelated cards
        goal_id = sdk.create_entity("object", "Sprint Scope Goal", objectKind="core:goal")["node"]["id"]
        addressed_issue = sdk.create_entity("object", "Goal Issue", objectKind="dev:issue")["node"]["id"]
        unrelated_card = sdk.create_entity("object", "Unrelated Sprint Card", objectKind="pm:card")["node"]["id"]
        sp_scope = sdk.create_entity(
            "object",
            "Scope Sprint",
            objectKind="pm:sprint",
            validFrom="2027-04-01",
            validTo="2027-04-14",
        )["node"]["id"]
        sdk.link_entities("addresses", addressed_issue, goal_id, direction="->")
        sdk.link_entities("partOfSprint", sp_scope, addressed_issue, operator=True)
        sdk.link_entities("partOfSprint", sp_scope, unrelated_card, operator=True)
        gc = goal_cascade_projection(sdk, goal_id, depth=3)
        assert {n["id"] for n in gc["nodes"]} == {addressed_issue}

        # Separate goal directly addressed by the sprint catches outgoing-only partOfSprint leaks
        goal_sprint = sdk.create_entity("object", "Sprint Direct Goal", objectKind="core:goal")["node"]["id"]
        sdk.link_entities("addresses", sp_scope, goal_sprint, direction="->")
        gc_sprint = goal_cascade_projection(sdk, goal_sprint, depth=3)
        assert {n["id"] for n in gc_sprint["nodes"]} == {sp_scope}
    finally:
        sdk.close()


def test_r5_structural_stewardship_delegation_and_focus_operator_gates(sdk_factory):
    sdk = sdk_factory()
    try:
        # 1. _batch_work_children validates mechanism, lifecycle, and stored semantics
        parent = sdk.create_entity("object", "Parent Epic", objectKind="dev:epic")["node"]["id"]
        good_custom = sdk.create_entity("object", "Valid Custom Part", objectKind="dev:issue")["node"]["id"]
        bad_closed = sdk.create_entity("object", "Bad Closed Child", objectKind="dev:issue")["node"]["id"]
        bad_nand = sdk.create_entity("object", "Bad NAND Child", objectKind="dev:issue")["node"]["id"]
        bad_impl = sdk.create_entity("object", "Bad IMPL Child", objectKind="dev:issue")["node"]["id"]
        bad_term = sdk.create_entity("object", "Bad Terminal Child", objectKind="dev:issue")["node"]["id"]
        bad_conflict = sdk.create_entity("object", "Bad Conflict Child", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("hasPart", parent, good_custom, operator=True, label="customPart")
        _write_cypher(
            sdk,
            "MATCH (p:Object {id: $p}), (c1:Object {id: $c1}), (c2:Object {id: $c2}), "
            "(c3:Object {id: $c3}), (c4:Object {id: $c4}), (c5:Object {id: $c5}) "
            "CREATE (o1:Point {id: 'wc_closed', is_operator: true, op_type: 'coherence', label: 'hasPart', direction: '->', status: 'live', isClosed: true}) "
            "CREATE (p)-[:INPUT {idx: 0}]->(o1)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c1) "
            "CREATE (o2:Point {id: 'wc_nand', is_operator: true, op_type: 'NAND', label: 'hasPart', direction: '->', status: 'live'}) "
            "CREATE (p)-[:INPUT {idx: 0}]->(o2)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c2) "
            "CREATE (o3:Point {id: 'wc_impl', is_operator: true, op_type: 'IMPL', label: 'hasPart', direction: '->', status: 'live'}) "
            "CREATE (p)-[:INPUT {idx: 0}]->(o3)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c3) "
            "CREATE (o4:Point {id: 'wc_term', is_operator: true, op_type: 'coherence', label: 'hasPart', direction: '->', status: 'live', pipelineSlot: 'Terminal'}) "
            "CREATE (p)-[:INPUT {idx: 0}]->(o4)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c4) "
            "CREATE (o5:Point {id: 'wc_conflict', is_operator: true, op_type: 'coherence', label: 'hasPart', semantics: 'supports', direction: '->', status: 'live'}) "
            "CREATE (p)-[:INPUT {idx: 0}]->(o5)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(c5)",
            {
                "p": parent,
                "c1": bad_closed,
                "c2": bad_nand,
                "c3": bad_impl,
                "c4": bad_term,
                "c5": bad_conflict,
            },
        )
        for view in ("cascade", "timeline"):
            exp_p = work_cascade_projection(sdk, view=view, parent_id=parent)
            assert [i["id"] for i in exp_p["items"]] == [good_custom]

        # Valid IMPL `addresses` operator must still resolve as a structural child of Goal.
        goal_addr = sdk.create_entity("object", "Addressed Goal", objectKind="core:goal")["node"]["id"]
        work_addr = sdk.create_entity("object", "Addressing Work", objectKind="dev:issue")["node"]["id"]
        sdk.link_entities("addresses", work_addr, goal_addr, operator=True)
        exp_goal = work_cascade_projection(sdk, group_by="goal", parent_id=goal_addr)
        assert [i["id"] for i in exp_goal["items"]] == [work_addr]

        # 2. Stewardship, owner chips, and owner= focus enforce lifecycle, mechanism, and semantics
        owner = sdk.create_entity("subject", "Steward Owner", subjectKind="role")["node"]["id"]
        c_term = sdk.create_entity("object", "Terminal Op Card", objectKind="pm:card")["node"]["id"]
        c_bad_type = sdk.create_entity("object", "Contains Op Card", objectKind="pm:card")["node"]["id"]
        c_supports = sdk.create_entity("object", "Supports Labelled OwnedBy", objectKind="pm:card")["node"]["id"]
        c_related = sdk.create_entity("object", "Direct Related Only", objectKind="pm:card")["node"]["id"]
        c_custom = sdk.create_entity("object", "Custom Steward Card", objectKind="pm:card")["node"]["id"]

        sdk.link_entities("supports", c_supports, owner, operator=True, label="ownedBy")
        sdk.link_entities("related", c_related, owner)
        _write_cypher(
            sdk,
            "MATCH (s:Subject {id: $s}), (c1:Object {id: $c1}), (c2:Object {id: $c2}), (c3:Object {id: $c3}) "
            "CREATE (o1:Point {id: 'ow_term', is_operator: true, op_type: 'IMPL', label: 'assignedTo', semantics: 'managedBy', direction: '->', status: 'live', pipelineSlot: 'Terminal'}) "
            "CREATE (c1)-[:INPUT {idx: 0}]->(o1)-[:INPUT {idx: 1, label: 'assignedTo', direction: '->'}]->(s) "
            "CREATE (o2:Point {id: 'ow_badtype', is_operator: true, op_type: 'contains', label: 'assignedTo', semantics: 'managedBy', direction: '->', status: 'live'}) "
            "CREATE (c2)-[:INPUT {idx: 0}]->(o2)-[:INPUT {idx: 1, label: 'assignedTo', direction: '->'}]->(s) "
            "CREATE (o3:Point {id: 'ow_custom', is_operator: true, op_type: 'IMPL', label: 'customSteward', semantics: 'managedBy', direction: '->', status: 'live'}) "
            "CREATE (c3)-[:INPUT {idx: 0}]->(o3)-[:INPUT {idx: 1, label: 'customSteward', direction: '->'}]->(s)",
            {"s": owner, "c1": c_term, "c2": c_bad_type, "c3": c_custom},
        )

        # 3. Delegation validates stored semantics and allows custom-labelled managedBy
        bot_bad = sdk.create_entity("subject", "Bad Bot", subjectKind="agent")["node"]["id"]
        bot_attendee = sdk.create_entity("subject", "Attendee Bot", subjectKind="agent")["node"]["id"]
        bot_good = sdk.create_entity("subject", "Good Bot", subjectKind="agent")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (s:Subject {id: $s}), (bb:Subject {id: $bb}), (ba:Subject {id: $ba}), (bg:Subject {id: $bg}) "
            "CREATE (od1:Point {id: 'del_bad', is_operator: true, op_type: 'IMPL', label: 'reportsTo', semantics: 'supports', direction: '->', status: 'live'}) "
            "CREATE (bb)-[:INPUT {idx: 0}]->(od1)-[:INPUT {idx: 1, label: 'reportsTo', direction: '->'}]->(s) "
            "CREATE (od2:Point {id: 'del_good', is_operator: true, op_type: 'coherence', label: 'delegatedHelper', semantics: 'managedBy', direction: '->', status: 'live'}) "
            "CREATE (bg)-[:INPUT {idx: 0}]->(od2)-[:INPUT {idx: 1, label: 'delegatedHelper', direction: '->'}]->(s) "
            "CREATE (od3:Point {id: 'del_attendee', is_operator: true, op_type: 'IMPL', label: 'attendee', semantics: 'participatesIn', direction: '->', status: 'live'}) "
            "CREATE (ba)-[:INPUT {idx: 0}]->(od3)-[:INPUT {idx: 1, label: 'attendee', direction: '->'}]->(s)",
            {"s": owner, "bb": bot_bad, "ba": bot_attendee, "bg": bot_good},
        )

        top = work_cascade_projection(sdk, group_by="owner")
        assert [g["id"] for g in top["groups"]] == [owner]
        assert top["groups"][0]["child_count"] == 1
        unlinked_by_id = {u["id"]: u for u in top["unlinked"]["items"]}
        for wid in (c_term, c_bad_type, c_supports, c_related):
            assert wid in unlinked_by_id
            assert unlinked_by_id[wid]["owners"] == []

        exp_o = work_cascade_projection(sdk, group_by="owner", parent_id=owner)
        assert [i["id"] for i in exp_o["items"]] == [c_custom]
        assert [a["id"] for a in exp_o["parent"]["delegated_agents"]] == [bot_good]

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        tl_by_id = {i["id"]: i for i in [*tl["items"], *tl["unscheduled"]["items"]]}
        for wid in (c_term, c_bad_type, c_supports, c_related):
            assert tl_by_id[wid]["owners"] == []
            assert tl_by_id[wid]["parent_groups"] == []
        assert [o["id"] for o in tl_by_id[c_custom]["owners"]] == [owner]
        assert [g["id"] for g in tl_by_id[c_custom]["parent_groups"]] == [owner]

        top_focus = work_cascade_projection(sdk, group_by="owner", owner=owner)
        assert [g["id"] for g in top_focus["groups"]] == [owner]
        assert top_focus["groups"][0]["child_count"] == 1
        assert top_focus["unlinked"]["items"] == []
        tl_focus = work_cascade_projection(sdk, group_by="owner", view="timeline", owner=owner)
        assert [i["id"] for i in [*tl_focus["items"], *tl_focus["unscheduled"]["items"]]] == [c_custom]
    finally:
        sdk.close()


def test_r1_product_focus_same_owner_child_and_no_unassigned_leak(sdk_factory):
    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        prod_a = sdk.create_entity("object", "Product A", objectKind="product-strategy:product")["node"]["id"]
        epic = sdk.create_entity("object", "Parent Epic", objectKind="dev:epic")["node"]["id"]
        child = sdk.create_entity("object", "Focused Child", objectKind="dev:issue")["node"]["id"]
        unowned_child = sdk.create_entity("object", "Unowned Focused", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("ownedBy", epic, alice)
        sdk.link_entities("ownedBy", child, alice)
        sdk.link_entities("hasPart", epic, child)
        sdk.link_entities("hasPart", epic, unowned_child)
        sdk.link_entities("related", child, prod_a)
        sdk.link_entities("related", unowned_child, prod_a)

        top = work_cascade_projection(sdk, group_by="owner", product=prod_a)
        assert [g["id"] for g in top["groups"]] == [alice]
        assert top["groups"][0]["child_count"] == 1

        exp = work_cascade_projection(sdk, group_by="owner", parent_id=alice, product=prod_a)
        assert exp["parent"]["child_count"] == 1
        assert exp["parent"]["work_progress"] == top["groups"][0]["work_progress"]
        assert [i["id"] for i in exp["items"]] == [child]

        # epic is owned by Alice (never Unassigned); unowned_child remains visible in Unassigned
        unassigned_ids = [u["id"] for u in top["unlinked"]["items"]]
        assert epic not in unassigned_ids
        assert unowned_child in unassigned_ids
    finally:
        sdk.close()


def test_r1_non_id_work_and_subject_collision(sdk_factory):
    sdk = sdk_factory()
    try:
        _write_cypher(
            sdk,
            "CREATE (:Object {url: 'https://example.test/work-url', name: 'URL Work', objectKind: 'dev:issue', validFrom: '2027-02-01'}) "
            "CREATE (:Object {eventId: 'ev_work_only', name: 'EventId Work', objectKind: 'dev:issue', validFrom: '2027-02-02'}) "
            "CREATE (:Object {eventId: 'ev_dual_work', url: 'https://example.test/work-dual', name: 'Dual Work', objectKind: 'dev:issue', validFrom: '2027-02-03'}) "
            "CREATE (s:Subject {url: 'collision', name: 'Collision Owner', subjectKind: 'role'}) "
            "CREATE (w:Object {id: 'collision', name: 'Collision Work', objectKind: 'dev:issue'}) "
            "CREATE (t:Object {id: 'task_owned_by_collision', name: 'Owned Task', objectKind: 'dev:issue'}) "
            "CREATE (t)-[:ownedBy]->(s) "
            "CREATE (s2:Subject {url: 'collision2', name: 'Collision Owner 2', subjectKind: 'role'}) "
            "CREATE (w2:Object {id: 'collision2', name: 'Collision Owned Work', objectKind: 'dev:issue'}) "
            "CREATE (c2:Object {id: 'sprint_collision2', name: 'Collision Sprint', objectKind: 'pm:sprint', validFrom: '2027-02-05', validTo: '2027-02-19'}) "
            "CREATE (w2)-[:ownedBy]->(s2) "
            "CREATE (c2)-[:partOfSprint]->(w2) "
            "CREATE (s3:Subject {url: 'collision3', name: 'Collision Owner 3', subjectKind: 'role'}) "
            "CREATE (w3:Object {id: 'collision3', name: 'Collision Work 3', objectKind: 'dev:issue'}) "
            "CREATE (sup3:Subject {url: 'super3', name: 'Super Owner 3', subjectKind: 'role'}) "
            "CREATE (w3)-[:ownedBy]->(s3) "
            "CREATE (s3)-[:ownedBy]->(sup3)",
        )

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        sched_ids = {i["id"] for i in tl["items"]}
        assert {
            "https://example.test/work-url",
            "ev_work_only",
            "ev_dual_work",
            "collision2",
        }.issubset(sched_ids)
        tl_w2 = next(i for i in tl["items"] if i["id"] == "collision2")
        assert [o["id"] for o in tl_w2["owners"]] == ["collision2"]
        assert tl_w2["schedule"]["source"] == "cycle_inherited"

        top = work_cascade_projection(sdk, group_by="owner")
        grp_by_id = {g["id"]: g for g in top["groups"]}
        assert grp_by_id["collision"]["child_count"] == 1
        assert grp_by_id["collision2"]["child_count"] == 1
        unlinked_ids = {u["id"] for u in top["unlinked"]["items"]}
        assert "collision" in unlinked_ids
        assert {
            "https://example.test/work-url",
            "ev_work_only",
            "ev_dual_work",
        }.issubset(unlinked_ids)

        # Mode 1 expansion resolves Subject owner, not colliding Object work,
        # and keeps parent/child enrichment pins separate when IDs match across layers.
        exp1 = work_cascade_projection(sdk, group_by="owner", parent_id="collision")
        assert exp1["parent"]["title"] == "Collision Owner"
        assert [i["id"] for i in exp1["items"]] == ["task_owned_by_collision"]

        exp2 = work_cascade_projection(sdk, group_by="owner", parent_id="collision2")
        assert exp2["parent"]["title"] == "Collision Owner 2"
        assert [i["id"] for i in exp2["items"]] == ["collision2"]
        assert [o["id"] for o in exp2["items"][0]["owners"]] == ["collision2"]
        assert exp2["items"][0]["schedule"]["source"] == "cycle_inherited"

        # A colliding owned work item resolves on its own Object pin, not the owner's
        exp3 = work_cascade_projection(sdk, group_by="owner", parent_id="collision3")
        assert exp3["parent"]["title"] == "Collision Owner 3"
        assert [o["id"] for o in exp3["parent"]["owners"]] == ["super3"]
        assert [i["id"] for i in exp3["items"]] == ["collision3"]
        assert [o["id"] for o in exp3["items"][0]["owners"]] == ["collision3"]
    finally:
        sdk.close()


def test_r2_focus_bar_operator_visibility(sdk_factory):
    sdk = sdk_factory()
    try:
        owner_v = sdk.create_entity("subject", "Owner V", subjectKind="role")["node"]["id"]
        prod_p = sdk.create_entity("object", "Product P", objectKind="product-strategy:product")["node"]["id"]
        w_ev = sdk.create_entity("object", "Work Ev", objectKind="dev:issue")["node"]["id"]
        w_url = sdk.create_entity("object", "Work Url", objectKind="dev:issue")["node"]["id"]
        w_none = sdk.create_entity("object", "Work None", objectKind="dev:issue")["node"]["id"]
        w_prod = sdk.create_entity("object", "Work Prod", objectKind="dev:issue")["node"]["id"]
        _write_cypher(
            sdk,
            "MATCH (v:Subject {id: $v}), (p:Object {id: $p}), "
            "(we:Object {id: $we}), (wu:Object {id: $wu}), (wn:Object {id: $wn}), (wp:Object {id: $wp}) "
            "CREATE (op_ev:Point {eventId: 'deny_focus_ev', is_operator: true, op_type: 'coherence', "
            "label: 'ownedBy', direction: '->', status: 'live'}) "
            "CREATE (we)-[:INPUT {idx: 0}]->(op_ev)-[:INPUT {idx: 1, label: 'ownedBy', direction: '->'}]->(v) "
            "CREATE (op_url:Point {url: 'https://example.test/deny-focus-url', is_operator: true, op_type: 'coherence', "
            "label: 'ownedBy', direction: '->', status: 'live'}) "
            "CREATE (wu)-[:INPUT {idx: 0}]->(op_url)-[:INPUT {idx: 1, label: 'ownedBy', direction: '->'}]->(v) "
            "CREATE (op_none:Point {is_operator: true, op_type: 'coherence', "
            "label: 'ownedBy', direction: '->', status: 'live'}) "
            "CREATE (wn)-[:INPUT {idx: 0}]->(op_none)-[:INPUT {idx: 1, label: 'ownedBy', direction: '->'}]->(v) "
            "CREATE (op_prod:Point {eventId: 'deny_focus_prod', is_operator: true, op_type: 'coherence', "
            "label: 'related', direction: '->', status: 'live'}) "
            "CREATE (wp)-[:INPUT {idx: 0}]->(op_prod)-[:INPUT {idx: 1, label: 'related', direction: '->'}]->(p)",
            {"v": owner_v, "p": prod_p, "we": w_ev, "wu": w_url, "wn": w_none, "wp": w_prod},
        )
        policy = _DenySetPolicy({"deny_focus_ev", "https://example.test/deny-focus-url", "deny_focus_prod"})

        own_cas = work_cascade_projection(sdk, group_by="owner", owner=owner_v, visibility=policy)
        assert own_cas["groups"] == []
        assert own_cas["unlinked"]["items"] == []

        own_tl = work_cascade_projection(sdk, group_by="owner", view="timeline", owner=owner_v, visibility=policy)
        assert own_tl["items"] == []
        assert own_tl["unscheduled"]["items"] == []

        prod_tl = work_cascade_projection(sdk, group_by="owner", view="timeline", product=prod_p, visibility=policy)
        assert prod_tl["items"] == []
        assert prod_tl["unscheduled"]["items"] == []
    finally:
        sdk.close()


def test_r2_nested_unowned_grandchild_and_done_intermediate(sdk_factory):
    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        a = sdk.create_entity("object", "Top Epic", objectKind="dev:epic")["node"]["id"]
        b = sdk.create_entity("object", "Mid Story", objectKind="dev:issue")["node"]["id"]
        c = sdk.create_entity("object", "Leaf Unowned", objectKind="dev:issue")["node"]["id"]
        a2 = sdk.create_entity("object", "Top Epic 2", objectKind="dev:epic")["node"]["id"]
        b_done = sdk.create_entity("object", "Done Mid", objectKind="dev:issue", isClosed=True)["node"]["id"]
        c_unreach = sdk.create_entity("object", "Unreachable Leaf", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("ownedBy", a, alice)
        sdk.link_entities("ownedBy", b, alice)
        sdk.link_entities("hasPart", a, b)
        sdk.link_entities("hasPart", b, c)
        sdk.link_entities("ownedBy", a2, alice)
        sdk.link_entities("ownedBy", b_done, alice)
        sdk.link_entities("hasPart", a2, b_done)
        sdk.link_entities("hasPart", b_done, c_unreach)

        top = work_cascade_projection(sdk, group_by="owner")
        unlinked_ids = {u["id"] for u in top["unlinked"]["items"]}
        assert c not in unlinked_ids
        assert c_unreach in unlinked_ids

        exp_alice = work_cascade_projection(sdk, group_by="owner", parent_id=alice)
        assert {i["id"] for i in exp_alice["items"]} == {a, a2}
        exp_a = work_cascade_projection(sdk, group_by="owner", parent_id=a)
        assert [i["id"] for i in exp_a["items"]] == [b]
        exp_b = work_cascade_projection(sdk, group_by="owner", parent_id=b)
        assert [i["id"] for i in exp_b["items"]] == [c]
    finally:
        sdk.close()


def test_r2_inverted_explicit_and_inherited_schedules(sdk_factory):
    inv_explicit = _build_work_schedule(
        {"validFrom": "2027-04-02", "validTo": "2027-03-31"}, ["Object"]
    )
    assert inv_explicit["is_scheduled"] is False
    assert inv_explicit["source"] == "unscheduled"
    assert inv_explicit["valid_from"] is None
    assert inv_explicit["valid_to"] is None

    inv_cycle = {
        "id": "cyc_inv",
        "title": "Inverted Cycle",
        "kind": "product-strategy:planningCycle",
        "kind_label": "Planning Cycle",
        "valid_from": "2027-04-02",
        "valid_to": "2027-03-31",
    }
    inv_inherited = _build_work_schedule({}, ["Object"], planning_cycle=inv_cycle)
    assert inv_inherited["is_scheduled"] is False
    assert inv_inherited["source"] == "unscheduled"
    assert inv_inherited["valid_from"] is None
    assert inv_inherited["valid_to"] is None

    sdk = sdk_factory()
    try:
        w_exp = sdk.create_entity(
            "object",
            "Inverted Explicit",
            objectKind="dev:issue",
            validFrom="2027-04-02",
            validTo="2027-03-31",
        )["node"]["id"]
        cyc = sdk.create_entity(
            "object",
            "Inverted Cycle",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-04-02",
            validTo="2027-03-31",
        )["node"]["id"]
        w_inh = sdk.create_entity("object", "Inverted Inherited", objectKind="dev:issue")["node"]["id"]
        sdk.link_entities("hasPart", cyc, w_inh)

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        assert tl["items"] == []
        unsched_ids = {i["id"] for i in tl["unscheduled"]["items"]}
        assert {w_exp, w_inh}.issubset(unsched_ids)
        assert cyc not in {c["id"] for c in tl["planning_cycles"]}
    finally:
        sdk.close()


def test_r2_empty_primary_id_fallback_and_canonical_owner_focus(sdk_factory):
    sdk = sdk_factory()
    try:
        _write_cypher(
            sdk,
            "CREATE (o2:Subject {id: '', eventId: 'owner2', name: 'Owner Two', subjectKind: 'role'}) "
            "CREATE (o1:Subject {eventId: 'owner1', name: 'Owner One', subjectKind: 'role'}) "
            "CREATE (ou:Subject {url: 'https://example.test/owner-url', name: 'Owner URL', subjectKind: 'role'}) "
            "CREATE (od:Subject {eventId: 'owner_dual', url: 'https://example.test/owner-dual', name: 'Owner Dual', subjectKind: 'role'}) "
            "CREATE (w2:Object {id: 'work_for_o2', name: 'Work Two', objectKind: 'dev:issue'}) "
            "CREATE (ch:Object {id: '', url: 'https://example.test/child2', name: 'Child Two', objectKind: 'dev:issue'}) "
            "CREATE (sp:Object {id: '', url: 'https://example.test/cycle2', name: 'Cycle Two', objectKind: 'pm:sprint', validFrom: '2027-01-01', validTo: '2027-01-15'}) "
            "CREATE (w1:Object {id: 'work_for_o1', name: 'Work One', objectKind: 'dev:issue', validFrom: '2027-02-01'}) "
            "CREATE (w2)-[:ownedBy]->(o2) "
            "CREATE (w2)-[:hasPart]->(ch) "
            "CREATE (sp)-[:partOfSprint]->(w2) "
            "CREATE (w1)-[:ownedBy]->(o1)",
        )

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        w2_item = next(i for i in tl["items"] if i["id"] == "work_for_o2")
        assert [o["id"] for o in w2_item["owners"]] == ["owner2"]
        assert "https://example.test/cycle2" in {c["id"] for c in tl["planning_cycles"]}

        exp_w2 = work_cascade_projection(sdk, group_by="owner", parent_id="work_for_o2")
        assert {i["id"] for i in exp_w2["items"]} == {"https://example.test/child2"}
        exp_sp = work_cascade_projection(
            sdk, group_by="owner", parent_id="https://example.test/cycle2"
        )
        assert [i["id"] for i in exp_sp["items"]] == ["work_for_o2"]

        opts = focus_bar_options(sdk)
        opt_owner_ids = {o["id"] for o in opts["owners"]}
        assert {
            "owner1",
            "owner2",
            "https://example.test/owner-url",
            "owner_dual",
        }.issubset(opt_owner_ids)

        tl_f = work_cascade_projection(sdk, group_by="owner", view="timeline", owner="owner1")
        assert [i["id"] for i in tl_f["items"]] == ["work_for_o1"]
        cas_f = work_cascade_projection(sdk, group_by="owner", owner="owner1")
        assert [g["id"] for g in cas_f["groups"]] == ["owner1"]
    finally:
        sdk.close()


def test_operator_semantics_resolved_and_closed_or_non_coherence_ignored(sdk_factory):
    sdk = sdk_factory()
    try:
        cycle = sdk.create_entity(
            "object",
            "Custom Cycle",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-04-01",
            validTo="2027-06-30",
        )["node"]["id"]
        in_custom = sdk.create_entity(
            "object", "Custom Labelled Member", objectKind="dev:issue"
        )["node"]["id"]
        closed_member = sdk.create_entity(
            "object", "Closed Op Member", objectKind="dev:issue"
        )["node"]["id"]
        impl_member = sdk.create_entity(
            "object", "Non-coherence Op Member", objectKind="dev:issue"
        )["node"]["id"]
        dep_a = sdk.create_entity("object", "Custom Dep A", objectKind="dev:issue")["node"]["id"]
        dep_b = sdk.create_entity("object", "Custom Dep B", objectKind="dev:issue")["node"]["id"]
        closed_a = sdk.create_entity("object", "Closed Dep A", objectKind="dev:issue")["node"]["id"]
        closed_b = sdk.create_entity("object", "Closed Dep B", objectKind="dev:issue")["node"]["id"]

        # Custom label persists its semantics — the cycle link and dependency still resolve.
        sdk.link_entities("hasPart", cycle, in_custom, operator=True, label="includesGoal")
        sdk.link_entities("dependsOn", dep_a, dep_b, label="requiresApproval")

        # A closed coherence operator grants nothing.
        closed_cycle_op = sdk.link_entities("hasPart", cycle, closed_member, operator=True)
        closed_dep_op = sdk.link_entities("blocks", closed_a, closed_b, operator=True)
        sdk._get_proj().g.query(
            "MATCH (op:Point) WHERE op.id IN $oids SET op.isClosed = true",
            params={"oids": [closed_cycle_op["id"], closed_dep_op["id"]]},
        )

        # A non-coherence operator labelled hasPart grants nothing.
        _write_cypher(
            sdk,
            "MATCH (c:Object {id: $c}), (m:Object {id: $m}) "
            "CREATE (op:Point {id: 'impl_cycle_op', is_operator: true, op_type: 'IMPL', "
            "label: 'hasPart', direction: '->', status: 'live', semantics: 'hasPart'}) "
            "CREATE (c)-[:INPUT {idx: 0}]->(op)-[:INPUT {idx: 1, label: 'hasPart', direction: '->'}]->(m)",
            {"c": cycle, "m": impl_member},
        )

        tl = work_cascade_projection(sdk, view="timeline")
        sched = {i["id"]: i for i in tl["items"]}
        unsched = {i["id"]: i for i in tl["unscheduled"]["items"]}

        assert sched[in_custom]["schedule"]["planning_cycle"]["id"] == cycle
        assert unsched[closed_member]["schedule"].get("planning_cycle") is None
        assert unsched[impl_member]["schedule"].get("planning_cycle") is None

        dep_pairs = {
            (d["blocker_id"], d["blocked_id"], d["predicate"]) for d in tl["dependencies"]
        }
        assert any({x, y} == {dep_a, dep_b} and p == "dependsOn" for x, y, p in dep_pairs)
        assert not any({x, y} == {closed_a, closed_b} for x, y, _p in dep_pairs)

        # A closed structural operator grants no hierarchy child either.
        epic = sdk.create_entity("object", "Structural Epic", objectKind="dev:epic")["node"]["id"]
        child_open = sdk.create_entity("object", "Open Child", objectKind="dev:issue")["node"]["id"]
        child_closed = sdk.create_entity("object", "Closed Child", objectKind="dev:issue")["node"]["id"]
        sdk.link_entities("hasPart", epic, child_open, operator=True)
        closed_struct_op = sdk.link_entities("hasPart", epic, child_closed, operator=True)
        sdk._get_proj().g.query(
            "MATCH (op:Point {id: $oid}) SET op.isClosed = true",
            params={"oid": closed_struct_op["id"]},
        )
        expanded = work_cascade_projection(sdk, parent_id=epic)
        assert [i["id"] for i in expanded["items"]] == [child_open]
        assert expanded["parent"]["child_count"] == 1

        # IMPL assignedTo operator resolves across owner Mode 2, Mode 1, and Mode 3.
        assigned_owner = sdk.create_entity("subject", "Assigned Owner", subjectKind="role")["node"]["id"]
        assigned_card = sdk.create_entity("object", "Assigned Card", objectKind="pm:card")["node"]["id"]
        sdk.link_entities("assignedTo", assigned_card, assigned_owner, operator=True)

        top_owner = work_cascade_projection(sdk, group_by="owner")
        assert assigned_owner in [g["id"] for g in top_owner["groups"]]
        exp_owner = work_cascade_projection(sdk, group_by="owner", parent_id=assigned_owner)
        assert [i["id"] for i in exp_owner["items"]] == [assigned_card]
        tl_owner = work_cascade_projection(sdk, group_by="owner", view="timeline")
        tl_card = next(
            i
            for i in [*tl_owner["items"], *tl_owner["unscheduled"]["items"]]
            if i["id"] == assigned_card
        )
        assert [g["id"] for g in tl_card["parent_groups"]] == [assigned_owner]
    finally:
        sdk.close()


def test_r1_cyclic_nesting_preserves_representative(sdk_factory):
    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        a = sdk.create_entity("object", "Alpha Cycle", objectKind="dev:issue")["node"]["id"]
        b = sdk.create_entity("object", "Beta Cycle", objectKind="dev:issue")["node"]["id"]
        c = sdk.create_entity("object", "Gamma Unassigned", objectKind="dev:issue")["node"]["id"]
        d = sdk.create_entity("object", "Delta Unassigned", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("ownedBy", a, alice)
        sdk.link_entities("ownedBy", b, alice)
        sdk.link_entities("hasPart", a, b)
        sdk.link_entities("hasPart", b, a)
        sdk.link_entities("hasPart", c, d)
        sdk.link_entities("hasPart", d, c)

        top = work_cascade_projection(sdk, group_by="owner")
        assert [g["id"] for g in top["groups"]] == [alice]
        assert top["groups"][0]["child_count"] == 1
        assert [u["id"] for u in top["unlinked"]["items"]] == [d]

        exp = work_cascade_projection(sdk, group_by="owner", parent_id=alice)
        assert [i["id"] for i in exp["items"]] == [a]
        peer = work_cascade_projection(sdk, group_by="owner", parent_id=a)
        assert [i["id"] for i in peer["items"]] == [b]
    finally:
        sdk.close()


def test_r1_temporal_utc_sort_partial_drift_invalid_and_overflow(sdk_factory):
    cycle = {
        "id": "cyc_q1",
        "title": "Q1 2027",
        "kind": "product-strategy:planningCycle",
        "kind_label": "Planning Cycle",
        "valid_from": "2027-01-01",
        "valid_to": "2027-03-31",
    }

    # Partial start after cycle end must NOT inherit inverted valid_to and MUST emit drift
    after = _build_work_schedule({"validFrom": "2027-04-02"}, ["Object"], planning_cycle=cycle)
    assert after["valid_from"] == "2027-04-02"
    assert after["valid_to"] is None
    assert after["drift_advisory"] is not None
    assert after["drift_advisory"]["code"] == "outside_planning_cycle"
    assert "starts after" in after["drift_advisory"]["message"]

    # Symmetric: partial end before cycle start must NOT inherit inverted valid_from and MUST emit drift
    before = _build_work_schedule({"validTo": "2026-12-20"}, ["Object"], planning_cycle=cycle)
    assert before["valid_from"] is None
    assert before["valid_to"] == "2026-12-20"
    assert before["drift_advisory"] is not None
    assert before["drift_advisory"]["code"] == "outside_planning_cycle"
    assert "ends before" in before["drift_advisory"]["message"]

    # Invalid & overflowing dates must not crash or schedule
    assert _parse_temporal_bound("9999-12-31T23:59:59-07:00", is_end=False) is None
    invalid = _build_work_schedule({"validFrom": "not-a-date"}, ["Object"])
    assert invalid["is_scheduled"] is False
    assert invalid["source"] == "unscheduled"
    assert invalid["valid_from"] is None

    overflow_with_cycle = _build_work_schedule(
        {"validFrom": "9999-12-31T23:59:59-07:00"}, ["Object"], planning_cycle=cycle
    )
    assert overflow_with_cycle["source"] == "cycle_inherited"
    assert overflow_with_cycle["valid_from"] == "2027-01-01"
    assert overflow_with_cycle["valid_to"] == "2027-03-31"

    sdk = sdk_factory()
    try:
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        bob = sdk.create_entity("subject", "Bob", subjectKind="role")["node"]["id"]
        w_later = sdk.create_entity(
            "object",
            "Offset Later",
            objectKind="dev:issue",
            validFrom="2027-01-01T00:00:00-08:00",  # 08:00Z
        )["node"]["id"]
        w_earlier = sdk.create_entity(
            "object",
            "UTC Earlier",
            objectKind="dev:issue",
            validFrom="2027-01-01T05:00:00Z",  # 05:00Z
        )["node"]["id"]
        w_bad = sdk.create_entity(
            "object",
            "Invalid Date",
            objectKind="dev:issue",
            validFrom="not-a-date",
        )["node"]["id"]
        cyc_q1 = sdk.create_entity(
            "object",
            "Cycle Q1",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-02-01",
            validTo="2027-03-31",
        )["node"]["id"]
        w_overflow = sdk.create_entity(
            "object",
            "Overflow Date",
            objectKind="dev:issue",
            validFrom="9999-12-31T23:59:59-07:00",
        )["node"]["id"]
        sdk.create_entity(
            "object",
            "Cycle Offset Later",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01T00:00:00-08:00",
        )
        sdk.create_entity(
            "object",
            "Cycle UTC Earlier",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01T05:00:00Z",
        )
        sdk.link_entities("hasPart", cyc_q1, w_overflow)
        sdk.link_entities("ownedBy", w_earlier, alice)
        sdk.link_entities("managedBy", w_earlier, alice)
        sdk.link_entities("ownedBy", w_earlier, bob)

        tl = work_cascade_projection(sdk, group_by="owner", view="timeline")
        sched_ids = [i["id"] for i in tl["items"]]
        assert sched_ids.index(w_earlier) < sched_ids.index(w_later)
        assert w_bad in [i["id"] for i in tl["unscheduled"]["items"]]
        assert w_overflow in sched_ids

        # limit=1 pagination returns 05:00Z item first
        p1 = work_cascade_projection(sdk, group_by="owner", view="timeline", limit=1, offset=0)
        assert [i["id"] for i in p1["items"]] == [w_earlier]

        # Planning cycles sorted by UTC instant
        cyc_titles = [c["title"] for c in tl["planning_cycles"]]
        assert cyc_titles.index("Cycle UTC Earlier") < cyc_titles.index("Cycle Offset Later")

        # Duplicate owner edges (ownedBy + managedBy) deduplicated in timeline parent_groups
        earlier_item = next(i for i in tl["items"] if i["id"] == w_earlier)
        parent_ids = [g["id"] for g in earlier_item["parent_groups"]]
        assert len(parent_ids) == 2
        assert set(parent_ids) == {alice, bob}
    finally:
        sdk.close()


def test_http_route_owner_and_timeline(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sm_17153.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    org = {
        "org_id": "test_team_17153",
        "key_id": "k-17153",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": "test_team_17153",
        "scopes": ["graphs:read"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000009",
        "membership_role": "viewer",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    seed = TortoiseSDK(db_path=db_file, namespace="test_team_17153")
    try:
        alice = seed.create_entity("subject", "Alice Lead", subjectKind="role")["node"]["id"]
        cyc = seed.create_entity(
            "object",
            "Q1 2027",
            objectKind="product-strategy:planningCycle",
            validFrom="2027-01-01",
            validTo="2027-03-31",
        )["node"]["id"]
        epic = seed.create_entity("object", "Timeline Feature", objectKind="dev:epic")["node"]["id"]
        seed.link_entities("ownedBy", epic, alice)
        seed.link_entities("hasPart", cyc, epic)
    finally:
        seed.close()

    try:
        r_owner = client.get("/v1/sense-making/work?group_by=owner")
        assert r_owner.status_code == 200, r_owner.text
        b_owner = r_owner.json()
        assert b_owner["group_by"] == "owner"
        assert b_owner["view"] == "cascade"
        assert [g["id"] for g in b_owner["groups"]] == [alice]

        r_tl = client.get("/v1/sense-making/work?group_by=owner&view=timeline")
        assert r_tl.status_code == 200, r_tl.text
        b_tl = r_tl.json()
        assert b_tl["mode"] == "timeline"
        assert b_tl["view"] == "timeline"
        assert [i["id"] for i in b_tl["items"]] == [epic]
        assert b_tl["items"][0]["schedule"]["source"] == "cycle_inherited"
        assert b_tl["items"][0]["parent_groups"][0]["id"] == alice

        r_bad = client.get("/v1/sense-making/work?view=invalid")
        assert r_bad.status_code == 422

        r_layer = client.get(
            f"/v1/sense-making/work?group_by=owner&parent_id={epic}&parent_layer=Object"
        )
        assert r_layer.status_code == 200, r_layer.text
        assert r_layer.json()["parent_layer"] == "Object"

        r_bad_layer = client.get("/v1/sense-making/work?parent_layer=Bogus")
        assert r_bad_layer.status_code == 422

        r_miss_layer = client.get(
            f"/v1/sense-making/work?group_by=owner&parent_id={epic}&parent_layer=Point"
        )
        assert r_miss_layer.status_code == 404
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_r3_parent_layer_disambiguation_and_focused_child_count_parity(sdk_factory):
    sdk = sdk_factory()
    try:
        with pytest.raises(ValueError, match="parent_layer"):
            work_cascade_projection(sdk, parent_id="x", parent_layer="Bogus")

        _write_cypher(
            sdk,
            "CREATE (s:Subject {url: 'collision_deep', name: 'Deep Owner', subjectKind: 'role'}) "
            "CREATE (w:Object {id: 'collision_deep', name: 'Deep Work', objectKind: 'dev:epic'}) "
            "CREATE (leaf:Object {id: 'leaf_deep', name: 'Deep Leaf', objectKind: 'dev:issue'}) "
            "CREATE (w)-[:ownedBy]->(s) "
            "CREATE (w)-[:hasPart]->(leaf)",
        )

        # Expanding Subject returns colliding Object work; explicit parent_layer="Object" reaches leaf_deep
        exp_owner = work_cascade_projection(sdk, group_by="owner", parent_id="collision_deep")
        assert exp_owner["parent_layer"] == "Subject"
        assert [i["id"] for i in exp_owner["items"]] == ["collision_deep"]
        assert exp_owner["items"][0]["layer"] == "Object"
        assert exp_owner["items"][0]["child_count"] == 1

        exp_owner_explicit = work_cascade_projection(
            sdk, group_by="owner", parent_id="collision_deep", parent_layer="Subject"
        )
        assert exp_owner_explicit["parent_layer"] == "Subject"
        assert [i["id"] for i in exp_owner_explicit["items"]] == ["collision_deep"]

        exp_work = work_cascade_projection(
            sdk, group_by="owner", parent_id="collision_deep", parent_layer="Object"
        )
        assert exp_work["parent_layer"] == "Object"
        assert exp_work["total_count"] == 1
        assert [i["id"] for i in exp_work["items"]] == ["leaf_deep"]

        with pytest.raises(SenseMakingNotFoundError):
            work_cascade_projection(
                sdk, group_by="owner", parent_id="leaf_deep", parent_layer="Point"
            )

        # Focused child_count parity across Mode 1 expansion, Mode 2 unlinked tray, and Mode 3 timeline
        alice = sdk.create_entity("subject", "Alice", subjectKind="role")["node"]["id"]
        prod_p = sdk.create_entity("object", "Product P", objectKind="product-strategy:product")["node"]["id"]
        prod_p2 = sdk.create_entity("object", "Product P2", objectKind="product-strategy:product")["node"]["id"]
        a = sdk.create_entity("object", "Focused A", objectKind="dev:epic")["node"]["id"]
        b = sdk.create_entity("object", "Unfocused B", objectKind="dev:issue")["node"]["id"]
        c = sdk.create_entity("object", "Unowned C", objectKind="dev:issue")["node"]["id"]
        u = sdk.create_entity("object", "Unlinked Parent", objectKind="dev:epic")["node"]["id"]
        u1 = sdk.create_entity("object", "Unlinked Focused Child", objectKind="dev:issue")["node"]["id"]
        u2 = sdk.create_entity("object", "Unlinked Other Child", objectKind="dev:issue")["node"]["id"]
        u3 = sdk.create_entity("object", "Unlinked Deep Focused", objectKind="dev:issue")["node"]["id"]

        sdk.link_entities("ownedBy", a, alice)
        sdk.link_entities("ownedBy", b, alice)
        sdk.link_entities("hasPart", a, b)
        sdk.link_entities("hasPart", b, c)
        sdk.link_entities("related", a, prod_p)
        sdk.link_entities("related", a, prod_p2)
        sdk.link_entities("related", c, prod_p2)
        sdk.link_entities("hasPart", u, u1)
        sdk.link_entities("hasPart", u, u2)
        sdk.link_entities("hasPart", u2, u3)
        sdk.link_entities("related", u1, prod_p)
        sdk.link_entities("related", u3, prod_p)

        exp_a_p = work_cascade_projection(sdk, group_by="owner", parent_id=a, product=prod_p)
        assert [i["id"] for i in exp_a_p["items"]] == [b]
        assert exp_a_p["items"][0]["child_count"] == 0
        assert exp_a_p["items"][0]["has_children"] is False

        exp_b_p = work_cascade_projection(sdk, group_by="owner", parent_id=b, product=prod_p)
        assert exp_b_p["items"] == []
        assert exp_b_p["total_count"] == 0

        exp_a_p2 = work_cascade_projection(sdk, group_by="owner", parent_id=a, product=prod_p2)
        assert [i["id"] for i in exp_a_p2["items"]] == [b]
        assert exp_a_p2["items"][0]["child_count"] == 1
        assert exp_a_p2["items"][0]["has_children"] is True

        exp_b_p2 = work_cascade_projection(sdk, group_by="owner", parent_id=b, product=prod_p2)
        assert exp_b_p2["total_count"] == 1
        assert [i["id"] for i in exp_b_p2["items"]] == [c]

        top_p = work_cascade_projection(sdk, group_by="owner", product=prod_p)
        unlinked_by_id = {i["id"]: i for i in top_p["unlinked"]["items"]}
        assert u in unlinked_by_id
        assert u2 in unlinked_by_id
        assert u1 not in unlinked_by_id
        assert u3 not in unlinked_by_id
        assert unlinked_by_id[u]["child_count"] == 1
        assert unlinked_by_id[u2]["child_count"] == 1
        exp_u_p = work_cascade_projection(sdk, group_by="owner", parent_id=u, product=prod_p)
        assert [i["id"] for i in exp_u_p["items"]] == [u1]
        exp_u2_p = work_cascade_projection(sdk, group_by="owner", parent_id=u2, product=prod_p)
        assert [i["id"] for i in exp_u2_p["items"]] == [u3]

        tl_p = work_cascade_projection(sdk, group_by="owner", view="timeline", product=prod_p)
        tl_u = next(i for i in tl_p["unscheduled"]["items"] if i["id"] == u)
        assert tl_u["child_count"] == 1
    finally:
        sdk.close()
