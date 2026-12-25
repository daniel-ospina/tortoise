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
from operator import methodcaller

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import (
    _batch_owner_work_children,
    _build_relation_catalog,
    _build_work_schedule,
    _collect_delegated_agents_for_owners,
    _collect_planning_cycles_for_entities,
    _collect_work_dependencies,
    _concept_caches_for_proj,
    _parse_temporal_bound,
    _safe_registry,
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

            # Focus matching a nested child must not be hidden by its same-owner parent
            by_child_prod = work_cascade_projection(sdk, group_by="owner", product=prod_child)
            assert [g["id"] for g in by_child_prod["groups"]] == [alice]
            assert by_child_prod["groups"][0]["child_count"] == 1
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

        # Link planning cycles in both directions + via operator; blocks edge to cycle must NOT act as membership
        sdk.link_entities("addresses", w_inherited, goal, direction="->")
        sdk.link_entities("ownedBy", w_inherited, owner_s)
        sdk.link_entities("related", w_inherited, cycle_q1)
        sdk.link_entities("hasPart", cycle_q1, w_drift)
        sdk.link_entities("partOfSprint", sprint_1, w_sprint)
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
            assert tl["total_scheduled"] == 4
            assert w_unsched in unsched_by_id
            assert unsched_by_id[w_unsched]["schedule"]["source"] == "unscheduled"
            assert unsched_by_id[w_unsched]["schedule"]["planning_cycle"] is None

            # Sorting by valid_from ascending
            sched_order = [item["id"] for item in tl["items"]]
            assert sched_order.index(w_drift) < sched_order.index(w_inherited) < sched_order.index(w_sprint)

            assert sched_by_id[w_inherited]["schedule"]["source"] == "cycle_inherited"
            assert sched_by_id[w_inherited]["schedule"]["valid_from"] == "2027-01-01"
            assert sched_by_id[w_inherited]["parent_groups"][0]["id"] == goal
            assert sched_by_id[w_inherited]["owners"][0]["id"] == owner_s

            assert sched_by_id[w_drift]["schedule"]["drift_advisory"] is not None
            assert sched_by_id[w_drift]["schedule"]["drift_advisory"]["cycle_id"] == cycle_q1
            assert sched_by_id[w_sprint]["schedule"]["planning_cycle"]["id"] == sprint_1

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


def test_explain_no_full_scans_on_new_pinned_helpers(sdk_factory):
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
        sdk.link_entities("related", w1, cyc)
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

        # Every captured pinned query starts with UNWIND + indexed MATCH; verify EXPLAIN plans have zero scans
        pinned_queries = [
            (q, p) for (q, p) in capture.queries if "UNWIND $" in q
        ]
        assert len(pinned_queries) >= 8
        for q, params in pinned_queries:
            plan_rows = orig_g.ro_query(f"EXPLAIN {q}", params=params).result_set
            plan_text = "\n".join(
                row[0].decode() if isinstance(row[0], bytes) else str(row[0])
                for row in plan_rows
            )
            assert "All Node Scan" not in plan_text, f"All Node Scan in:\n{q}\n{plan_text}"
            assert "Node By Label Scan" not in plan_text, f"Node By Label Scan in:\n{q}\n{plan_text}"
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
        seed.link_entities("related", epic, cyc)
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
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()
