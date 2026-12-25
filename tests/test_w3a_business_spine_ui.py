"""Wave 3A: Business Spine 4-Column Swimlane Matrix & Contested/Lock-In UI tests."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tortoise import hosted_api as ha
from tortoise import sense_making_routes as smr
from tortoise.probabilistic_supersession import (
    BAND_SETTLED,
    BAND_UNVERIFIED_CHALLENGE,
    approve_and_lock_in_supersession,
    corroborate_supersession,
    evaluate_and_record_supersession,
    make_transition_id,
    parse_transition_id,
    reject_supersession_challenge,
    restore_superseded_node,
    stamp_settled_supersession,
)
from tortoise.sdk import TortoiseSDK
from tortoise.sense_making import (
    build_workspace_url,
    business_spine_projection,
    entity_history_and_sources,
    focus_bar_options,
)


@dataclass(frozen=True)
class _StaticVisibility:
    allowed_ids: frozenset[str] | None

    def allows_node(self, entity_id: str) -> bool:
        if self.allowed_ids is None:
            return True
        return str(entity_id) in self.allowed_ids


@dataclass(frozen=True)
class _DenyPromote:
    def can_promote(self, _entity_id: str) -> bool:
        return False


def _seed_established_spine_graph(tmp_path: Path) -> tuple[TortoiseSDK, dict[str, str]]:
    sdk = TortoiseSDK(db_path=str(tmp_path / "w3a_spine.db"), namespace="w3a_spine")
    ids: dict[str, str] = {}

    # 4 primary Business Spine columns
    ids["segment"] = sdk.create_entity(
        "object", "Enterprise Platform Teams", objectKind="product-strategy:customerSegment"
    )["node"]["id"]
    ids["pain"] = sdk.create_entity(
        "object", "Fragmented context across teams", objectKind="product-strategy:customerProblem"
    )["node"]["id"]
    ids["product"] = sdk.create_entity(
        "object", "Living Operating Model", objectKind="product-strategy:product"
    )["node"]["id"]
    ids["journey"] = sdk.create_entity(
        "object", "Quarterly Strategy Review", objectKind="product-strategy:userJourney"
    )["node"]["id"]

    # 3 collapsible strips: marketing, system architecture, governance/constraints
    ids["channel"] = sdk.create_entity(
        "object", "Developer Docs Portal", objectKind="marketing:channel"
    )["node"]["id"]
    ids["infra"] = sdk.create_entity(
        "object", "Graph Projection Engine", objectKind="dev:infrastructure"
    )["node"]["id"]
    ids["software"] = sdk.create_entity(
        "object", "Onboarding importer service", objectKind="dev:software"
    )["node"]["id"]
    ids["rule"] = sdk.create_entity(
        "object", "Data retention rule", objectKind="core:rule"
    )["node"]["id"]
    ids["budget"] = sdk.create_entity(
        "object", "Q1 hiring budget", objectKind="core:budget"
    )["node"]["id"]
    ids["api_source"] = sdk.create_entity(
        "document", "Onboarding API Reference", documentKind="dev:apiSpec"
    )["node"]["id"]
    ids["brand_source"] = sdk.create_entity(
        "document", "Brand Voice Guide", documentKind="marketing:brandGuide"
    )["node"]["id"]

    # Daily Ops + Execution items (MUST NEVER leak onto Business Spine)
    ids["work_item"] = sdk.create_entity(
        "object", "Fix retry flake #991", objectKind="core:WorkItem"
    )["node"]["id"]
    ids["ops_problem"] = sdk.create_entity(
        "object", "Transient Redis timeout", objectKind="core:Problem"
    )["node"]["id"]
    ids["project"] = sdk.create_entity(
        "object", "Q4 Reliability Sprint", objectKind="core:Project"
    )["node"]["id"]

    # Cross-column links for hover/click-to-trace
    sdk.link_entities("related", ids["segment"], ids["pain"])
    sdk.link_entities("related", ids["product"], ids["pain"])
    sdk.link_entities("related", ids["product"], ids["journey"])

    # Establish `product` with 3 independent high-credibility sources + a Goal + a Decision
    ids["goal"] = sdk.create_entity("object", "Cut onboarding time by 50%", objectKind="core:goal")["node"]["id"]
    ids["decision"] = sdk.create_entity("event", "Adopt Living Spine", eventKind="decision")["node"]["id"]
    sdk.link_entities("addresses", ids["product"], ids["goal"])
    sdk.link_entities("related", ids["product"], ids["decision"])

    proj = sdk._get_proj()
    for i in range(1, 4):
        sid = f"src_spine_{i}"
        proj.g.query(
            "MERGE (s:Source {id: $sid}) "
            "SET s.url = $url, s.title = $title, s.credibilityTier = 'T1', s.sourceKind = 'document' "
            "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
            params={
                "sid": sid,
                "url": f"https://example.com/spec-{i}",
                "title": f"Architecture Spec {i}",
                "nid": ids["product"],
            },
        )
        ids[f"src_{i}"] = sid

    return sdk, ids


def test_spine_4column_and_2strip_grouping_and_zero_daily_ops_leakage(tmp_path: Path) -> None:
    sdk, ids = _seed_established_spine_graph(tmp_path)
    try:
        res = business_spine_projection(sdk, can_write=True)

        col_map = {c["id"]: c for c in res["columns"]}
        strip_map = {s["id"]: s for s in res["strips"]}

        assert list(col_map.keys()) == [
            "markets_segments",
            "pain_points_jobs",
            "products_features",
            "journeys_workflows",
        ]
        assert list(strip_map.keys()) == [
            "marketing_positioning",
            "system_architecture",
            "governance_constraints",
        ]

        assert ids["segment"] in {c["id"] for c in col_map["markets_segments"]["items"]}
        assert ids["pain"] in {c["id"] for c in col_map["pain_points_jobs"]["items"]}
        assert ids["product"] in {c["id"] for c in col_map["products_features"]["items"]}
        assert ids["journey"] in {c["id"] for c in col_map["journeys_workflows"]["items"]}
        assert ids["channel"] in {c["id"] for c in strip_map["marketing_positioning"]["items"]}
        assert ids["infra"] in {c["id"] for c in strip_map["system_architecture"]["items"]}
        assert ids["software"] in {c["id"] for c in strip_map["system_architecture"]["items"]}
        assert ids["api_source"] in {c["id"] for c in strip_map["system_architecture"]["items"]}
        assert ids["brand_source"] in {c["id"] for c in strip_map["marketing_positioning"]["items"]}
        assert ids["rule"] in {c["id"] for c in strip_map["governance_constraints"]["items"]}
        assert ids["budget"] in {c["id"] for c in strip_map["governance_constraints"]["items"]}

        # Commitment-lens owned kinds (`core:goal`, `core:decision`) belong to the
        # Goals / Decisions lenses — NEVER `products_features` (no catch-all sink).
        products_ids = {c["id"] for c in col_map["products_features"]["items"]}
        assert ids["goal"] not in products_ids
        assert ids["decision"] not in products_ids

        # Zero Daily Ops or Execution items on the Spine
        all_ids = {c["id"] for c in res["items"]}
        assert ids["work_item"] not in all_ids
        assert ids["ops_problem"] not in all_ids
        assert ids["project"] not in all_ids

        by_id = {c["id"]: c for c in res["items"]}

        # Cross-column neighbors populated for hover/click-to-trace
        assert ids["pain"] in by_id[ids["segment"]]["neighbors"]
        assert ids["segment"] in by_id[ids["pain"]]["neighbors"]
        assert ids["journey"] in by_id[ids["product"]]["neighbors"]

        # Grounding stages: established vs emerging, zero raw jargon
        prod_grounding = by_id[ids["product"]]["grounding"]
        assert prod_grounding["stage"] == "established"
        assert prod_grounding["stage_label"] == "Established"
        assert prod_grounding["distinct_sources"] >= 3
        assert "independent sources" in prod_grounding["how_established_summary"]
        for forbidden in ("T0", "T1", "T4", "LLR", "SPRT", "Staging"):
            assert forbidden not in prod_grounding["how_established_summary"]

        seg_grounding = by_id[ids["segment"]]["grounding"]
        assert seg_grounding["stage"] == "emerging"
        assert seg_grounding["stage_label"] == "Emerging"

        # Filters: q, stage, goal_id
        q_res = business_spine_projection(sdk, q="Quarterly Strategy")
        assert {c["id"] for c in q_res["items"]} == {ids["journey"]}

        est_res = business_spine_projection(sdk, stage="established")
        assert ids["product"] in {c["id"] for c in est_res["items"]}
        assert ids["segment"] not in {c["id"] for c in est_res["items"]}

        goal_res = business_spine_projection(sdk, goal_id=ids["goal"])
        assert ids["product"] in {c["id"] for c in goal_res["items"]}
    finally:
        sdk.close()


def test_spine_supersession_visibility_non_interference_16596_and_authority(
    tmp_path: Path, monkeypatch
) -> None:
    sdk, ids = _seed_established_spine_graph(tmp_path)
    try:
        replacement_id = sdk.create_entity(
            "object", "Living Operating Model v2", objectKind="product-strategy:product"
        )["node"]["id"]

        # Record a Band 1 contested supersession on the established product
        should_settle, rec = evaluate_and_record_supersession(
            sdk,
            ids["product"],
            replacement_id,
            label="Object",
            extra_sources=[
                {"id": "src_chal_1", "url": "https://example.com/chal-1", "credibilityTier": "T2"}
            ],
        )
        assert should_settle is False
        assert rec["band"] in ("unverified_challenge", "likely_superseded")

        # 1. Caller WITH visibility sees supersession pill + new_title + can_promote=True
        full_res = business_spine_projection(sdk, can_write=True)
        prod_card = next(c for c in full_res["items"] if c["id"] == ids["product"])
        assert prod_card["supersession"] is not None
        assert prod_card["supersession"]["band_label"] in ("Update suggested", "Likely outdated")
        assert prod_card["supersession"]["new_title"] == "Living Operating Model v2"
        assert prod_card["capabilities"]["can_promote"] is True

        contested_only = business_spine_projection(sdk, contested_only=True, can_write=True)
        assert [c["id"] for c in contested_only["items"]] == [ids["product"]]

        # 2. #16596 / perm-d7 non-interference: caller WITHOUT visibility to replacement_id
        #    MUST observe supersession=None (zero pill, zero contested leak)
        allowed = frozenset({ids["product"], ids["segment"], ids["pain"], ids["src_1"], ids["src_2"], ids["src_3"]})
        hidden_res = business_spine_projection(
            sdk, can_write=True, visibility=_StaticVisibility(allowed)
        )
        hidden_card = next(c for c in hidden_res["items"] if c["id"] == ids["product"])
        assert hidden_card["supersession"] is None

        # 3. Scoped PromotionAuthorityPolicy denying promotion surfaces can_promote=False
        denied_res = business_spine_projection(
            sdk, can_write=True, promotion_policy=_DenyPromote()
        )
        denied_card = next(c for c in denied_res["items"] if c["id"] == ids["product"])
        assert denied_card["capabilities"]["can_write"] is True
        assert denied_card["capabilities"]["can_promote"] is False

        # 4. Route integration: GET /v1/sense-making/spine returns workspace_url + capabilities
        app = FastAPI()
        app.include_router(smr.router)
        monkeypatch.setattr(ha, "_data_sdk", lambda _org, attach_projection=False: sdk)
        monkeypatch.setattr(ha, "_require_scope", lambda *_a, **_kw: None)

        async def _sync_offload(fn, op="", **_kw):
            return fn()

        monkeypatch.setattr(ha, "_read_offload", _sync_offload)
        app.dependency_overrides[ha.get_current_org_session_ungated] = lambda: {
            "org_id": "org-w3a",
            "key_id": None,
            "actor_user_id": "user-1",
            "membership_role": "owner",
            "graph_id": None,
            "graph_namespace": "w3a_spine",
        }

        client = TestClient(app)
        resp = client.get("/v1/sense-making/spine")
        assert resp.status_code == 200
        body = resp.json()
        assert body["workspace_url"].endswith("/#/map/spine")
        assert len(body["columns"]) == 4
        assert len(body["strips"]) == 3
        assert body["contested_count"] >= 1
    finally:
        sdk.close()


def test_spine_canonical_url_and_history_grounding_parity(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://app.example.com")
    assert build_workspace_url("spine", None) == "https://app.example.com/#/map/spine"
    assert (
        build_workspace_url("spine", "obj_123", drawer="supersession")
        == "https://app.example.com/#/map/spine/obj_123?drawer=supersession"
    )
    assert (
        build_workspace_url("business-spine", "obj_123")
        == "https://app.example.com/#/map/spine/obj_123"
    )

    sdk, ids = _seed_established_spine_graph(tmp_path)
    try:
        hist = entity_history_and_sources(sdk, ids["product"])
        assert "grounding" in hist
        assert hist["grounding"]["stage"] == "established"
        assert hist["grounding"]["stage_label"] == "Established"
        assert hist["entity"]["grounding"]["stage"] == "established"
    finally:
        sdk.close()


def test_spine_goal_filter_non_interference_hides_two_hop_via_restricted_intermediate(
    tmp_path: Path,
) -> None:
    """#16596 / perm-d7 non-interference: a Spine node reachable from a Goal ONLY
    through a hidden intermediate node MUST NOT be admitted when visibility excludes
    the intermediate node."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "w3a_goal_scope.db"), namespace="test_w3a_goal_scope")
    try:
        goal_id = sdk.create_entity("object", "Expand Enterprise ARR", objectKind="core:goal")[
            "node"
        ]["id"]
        direct_prod = sdk.create_entity(
            "object", "Direct Spine Product", objectKind="product-strategy:product"
        )["node"]["id"]
        hidden_mid = sdk.create_entity(
            "object", "Restricted Initiative", objectKind="core:Project"
        )["node"]["id"]
        two_hop_prod = sdk.create_entity(
            "object", "Two-Hop Spine Product", objectKind="product-strategy:product"
        )["node"]["id"]

        sdk.link_entities("addresses", direct_prod, goal_id)
        sdk.link_entities("addresses", hidden_mid, goal_id)
        sdk.link_entities("related", hidden_mid, two_hop_prod)

        # Full visibility: both direct and 2-hop products are in goal scope.
        full_vis = _StaticVisibility(frozenset({goal_id, direct_prod, hidden_mid, two_hop_prod}))
        full_res = business_spine_projection(sdk, goal_id=goal_id, visibility=full_vis)
        full_ids = {c["id"] for c in full_res["items"]}
        assert direct_prod in full_ids
        assert two_hop_prod in full_ids

        # Restricted visibility excluding `hidden_mid`: `two_hop_prod` MUST NOT be admitted!
        restricted_vis = _StaticVisibility(frozenset({goal_id, direct_prod, two_hop_prod}))
        restricted_res = business_spine_projection(
            sdk, goal_id=goal_id, visibility=restricted_vis
        )
        restricted_ids = {c["id"] for c in restricted_res["items"]}
        assert direct_prod in restricted_ids
        assert two_hop_prod not in restricted_ids
    finally:
        sdk.close()


def test_spine_locked_in_visibility_does_not_leak_through_grounding(tmp_path: Path) -> None:
    """#16596 / perm-d7: a hidden supersession challenge must not leak via grounding.locked_in."""
    sdk, ids = _seed_established_spine_graph(tmp_path)
    try:
        replacement_id = sdk.create_entity(
            "object", "Living Operating Model v2", objectKind="product-strategy:product"
        )["node"]["id"]
        approve_and_lock_in_supersession(
            sdk, ids["product"], new_id=replacement_id, actor_id="user-1"
        )

        full_hist = entity_history_and_sources(sdk, ids["product"])
        assert full_hist["supersession"] is not None
        assert full_hist["supersession"]["locked_in"] is True
        assert full_hist["grounding"]["locked_in"] is True

        allowed = frozenset(
            {ids["product"], ids["segment"], ids["pain"], ids["src_1"], ids["src_2"], ids["src_3"]}
        )
        hidden_hist = entity_history_and_sources(
            sdk, ids["product"], visibility=_StaticVisibility(allowed)
        )
        assert hidden_hist["supersession"] is None
        assert hidden_hist["grounding"]["locked_in"] is False
    finally:
        sdk.close()


def test_spine_position_ended_cards_are_hidden_from_active_view(
    tmp_path: Path,
) -> None:
    """A position-axis ended node is not an active card; completed reveals it."""
    sdk, _ids = _seed_established_spine_graph(tmp_path)
    try:
        live_id = sdk.create_entity(
            "object", "Live control product",
            objectKind="product-strategy:product",
        )["node"]["id"]
        closed_id = sdk.create_entity(
            "object", "Closed product",
            objectKind="product-strategy:product",
        )["node"]["id"]
        slot_id = sdk.create_entity(
            "object", "Terminal-slot product",
            objectKind="product-strategy:product",
        )["node"]["id"]
        sdk._update_entity(closed_id, isClosed=True)
        sdk._update_entity(slot_id, pipelineSlot="terminal")

        active_ids = {c["id"] for c in business_spine_projection(sdk)["items"]}
        assert live_id in active_ids
        assert closed_id not in active_ids, (
            "an isClosed node leaked onto the active spine")
        assert slot_id not in active_ids, (
            "a terminal-slot node leaked onto the active spine")

        completed_ids = {
            c["id"] for c in business_spine_projection(
                sdk, lifecycle="completed")["items"]
        }
        assert {live_id, closed_id, slot_id} <= completed_ids
    finally:
        sdk.close()


def test_focus_bar_includes_marketing_audience_and_spine_places_it_in_markets(
    tmp_path: Path,
) -> None:
    """Wave 3D: `marketing:audience` is a Focus Bar segment option and lands in
    the Markets & Segments column alongside customer segments."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "w3d_audience.db"), namespace="test_w3d_audience")
    try:
        seg = sdk.create_entity(
            "object", "Enterprise", objectKind="product-strategy:customerSegment"
        )["node"]["id"]
        aud = sdk.create_entity(
            "object", "Ops leaders audience", objectKind="marketing:audience"
        )["node"]["id"]

        opts = focus_bar_options(sdk)
        assert {o["id"] for o in opts["segments"]} >= {seg, aud}

        res = business_spine_projection(sdk)
        markets = next(c for c in res["columns"] if c["id"] == "markets_segments")
        assert {i["id"] for i in markets["items"]} >= {seg, aud}
    finally:
        sdk.close()

@pytest.mark.parametrize("layer,status", [
    ("point", "retracted"),
    ("object", "archived"),
    ("subject", "deprecated"),
    ("event", "draft"),
])
def test_restore_requires_supersession_state(tmp_path: Path, layer: str, status: str) -> None:
    sdk = TortoiseSDK(db_path=str(tmp_path / "restore.db"), namespace="test_restore_guard")
    try:
        attrs = {"eventKind": "decision"} if layer == "event" else {}
        node_id = sdk.create_entity(layer, "Restore guard fixture", **attrs)["node"]["id"]
        graph = sdk._get_proj().g
        params = {"nid": node_id, "status": status}
        graph.query("MATCH (n {id:$nid}) SET n.status = $status", params=params)
        with pytest.raises(ValueError, match="no supersession state"):
            restore_superseded_node(sdk, node_id)
        rows = graph.ro_query(
            "MATCH (n {id:$nid}) RETURN n.status", params={"nid": node_id}
        ).result_set
        assert rows == [[status]]
    finally:
        sdk.close()


def test_post_restore_supersession_returns_409_for_non_superseded_entity(
    tmp_path: Path, monkeypatch
) -> None:
    """POST /v1/sense-making/supersessions/{id}/restore returns HTTP 409 without
    reactivating an archived non-superseded entity, and does not mask unrelated ValueErrors."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "restore_route.db"), namespace="test_restore_route")
    orig_close = sdk.close
    try:
        node_id = sdk.create_entity(
            "object", "Archived non-superseded item", objectKind="core:goal", status="live"
        )["node"]["id"]
        graph = sdk._get_proj().g
        graph.query(
            "MATCH (n:Object {id:$nid}) SET n.status = 'archived'",
            params={"nid": node_id},
        )

        app = FastAPI()
        app.include_router(smr.router)
        monkeypatch.setattr(sdk, "close", lambda: None)
        monkeypatch.setattr(ha, "_data_sdk", lambda _org, attach_projection=False: sdk)
        monkeypatch.setattr(ha, "_require_scope", lambda *_a, **_kw: None)
        monkeypatch.setattr(ha, "_record_write_op", lambda *_a, **_kw: None)
        monkeypatch.setattr(ha, "_enqueue_dream", lambda *_a, **_kw: None)

        async def _sync_offload(fn, op="", **_kw):
            return fn()

        async def _noop_limit(*_a, **_kw):
            return {"allowed": True}

        monkeypatch.setattr(ha, "_read_offload", _sync_offload)
        monkeypatch.setattr(ha, "_graph_offload", _sync_offload)
        monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
        app.dependency_overrides[ha.get_current_org_session_ungated] = lambda: {
            "org_id": "org-restore",
            "key_id": None,
            "actor_user_id": "user-1",
            "membership_role": "owner",
            "graph_id": None,
            "graph_namespace": "test_restore_route",
        }

        client = TestClient(app)
        resp = client.post(
            f"/v1/sense-making/supersessions/{node_id}/restore",
            json={"reason": "undo"},
        )
        assert resp.status_code == 409, resp.text
        assert "superseded" in resp.json()["detail"].lower()
        rows = graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.status", params={"nid": node_id}
        ).result_set
        assert rows == [["archived"]]

        # Unrelated ValueError must not be masked as HTTP 409.
        from tortoise import probabilistic_supersession as ps

        def _boom(*_a, **_kw):
            raise ValueError("unexpected failure")

        monkeypatch.setattr(ps, "restore_superseded_node", _boom)
        boom_resp = client.post(
            f"/v1/sense-making/supersessions/{node_id}/restore",
            json={"reason": "undo"},
        )
        assert boom_resp.status_code == 422, boom_resp.text
        assert "unexpected failure" in boom_resp.json()["detail"]
    finally:
        orig_close()


def _make_supersession_test_client(sdk: TortoiseSDK, monkeypatch, *, namespace: str) -> TestClient:
    app = FastAPI()
    app.include_router(smr.router)
    monkeypatch.setattr(sdk, "close", lambda: None)
    monkeypatch.setattr(ha, "_data_sdk", lambda _org, attach_projection=False: sdk)
    monkeypatch.setattr(ha, "_require_scope", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "_record_write_op", lambda *_a, **_kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *_a, **_kw: None)

    async def _sync_offload(fn, op="", **_kw):
        return fn()

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_read_offload", _sync_offload)
    monkeypatch.setattr(ha, "_graph_offload", _sync_offload)
    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    app.dependency_overrides[ha.get_current_org_session_ungated] = lambda: {
        "org_id": f"org-{namespace}",
        "key_id": None,
        "actor_user_id": "user-1",
        "membership_role": "owner",
        "graph_id": None,
        "graph_namespace": namespace,
    }
    return TestClient(app)


def test_post_approve_supersession_rejects_dual_key_event_self_supersession(
    tmp_path: Path, monkeypatch
) -> None:
    """Dual-key Event passed as both id and eventId must be rejected with HTTP 422."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "self_sup.db"), namespace="test_self_sup")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE (:Event {id: 'ev-self-id', eventId: 'ev-self-legacy', "
            "eventKind: 'decision', status: 'live', name: 'Dual-key Decision'})"
        )
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_self_sup")

        resp_body = client.post(
            "/v1/sense-making/supersessions/ev-self-id/approve",
            json={"new_id": "ev-self-legacy"},
        )
        assert resp_body.status_code == 422, resp_body.text
        assert "resolve to the same node" in resp_body.text, resp_body.text

        tid = make_transition_id("ev-self-id", "ev-self-legacy")
        resp_tid = client.post(
            f"/v1/sense-making/supersessions/{tid}/approve",
            json={},
        )
        assert resp_tid.status_code == 422, resp_tid.text
        assert "resolve to the same node" in resp_tid.text, resp_tid.text

        rows = graph.ro_query(
            "MATCH (e:Event {id: 'ev-self-id'}) RETURN e.status, e.supersededBy"
        ).result_set
        assert rows == [["live", None]]
    finally:
        orig_close()


def test_post_restore_supersession_rejects_rejected_pending_and_successor_entities(
    tmp_path: Path, monkeypatch
) -> None:
    """Restore must return HTTP 409 without reactivating deprecated entities that were
    never superseded (rejected challenge, pending challenge, or settled successor)."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "restore_guards.db"), namespace="test_restore_guards")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_restore_guards")

        def _seed_pair(tag: str) -> tuple[str, str]:
            old_id = sdk.create_entity(
                "object", f"Predecessor {tag}", objectKind="core:goal", status="live"
            )["node"]["id"]
            new_id = sdk.create_entity(
                "object", f"Successor {tag}", objectKind="core:goal", status="live"
            )["node"]["id"]
            for idx in range(1, 4):
                graph.query(
                    "MERGE (s:Source {id: $sid}) "
                    "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                    "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
                    params={
                        "sid": f"src-{tag}-{idx}",
                        "url": f"https://example.test/{tag}-{idx}",
                        "nid": old_id,
                    },
                )
            return old_id, new_id

        # 1. Deprecated predecessor after rejected challenge
        rej_old, rej_new = _seed_pair("rej")
        should_settle, _ = evaluate_and_record_supersession(
            sdk, rej_old, rej_new, label="Object",
            extra_sources=[{"id": "rej-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        reject_supersession_challenge(sdk, rej_old, actor_id="user-1", reason="keep")
        graph.query(
            "MATCH (n:Object {id:$nid}) SET n.status = 'deprecated'",
            params={"nid": rej_old},
        )
        r1 = client.post(
            f"/v1/sense-making/supersessions/{rej_old}/restore", json={"reason": "undo"}
        )
        assert r1.status_code == 409, r1.text
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.status", params={"nid": rej_old}
        ).result_set == [["deprecated"]]

        # 2. Deprecated predecessor with pending Band 1 challenge
        pend_old, pend_new = _seed_pair("pend")
        should_settle, pend_meta = evaluate_and_record_supersession(
            sdk, pend_old, pend_new, label="Object",
            extra_sources=[{"id": "pend-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert pend_meta["band"] == "unverified_challenge"
        graph.query(
            "MATCH (n:Object {id:$nid}) SET n.status = 'deprecated'",
            params={"nid": pend_old},
        )
        r2 = client.post(
            f"/v1/sense-making/supersessions/{pend_old}/restore", json={"reason": "undo"}
        )
        assert r2.status_code == 409, r2.text
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.status", params={"nid": pend_old}
        ).result_set == [["deprecated"]]

        # 3. Deprecated successor of a settled replacement
        set_old, set_new = _seed_pair("set")
        approve_and_lock_in_supersession(
            sdk, set_old, new_id=set_new, actor_id="user-1", reason="approved"
        )
        graph.query(
            "MATCH (n:Object {id:$nid}) SET n.status = 'deprecated'",
            params={"nid": set_new},
        )
        r3 = client.post(
            f"/v1/sense-making/supersessions/{set_new}/restore", json={"reason": "undo"}
        )
        assert r3.status_code == 409, r3.text
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.status", params={"nid": set_new}
        ).result_set == [["deprecated"]]
    finally:
        orig_close()


def test_post_restore_supersession_rejects_overlapping_challenges_on_successor(
    tmp_path: Path, monkeypatch
) -> None:
    """Overlapping challenges (pending B->C then approve A->B) must not let restore
    treat B as superseded or strip C's pending challenge metadata."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "overlap.db"), namespace="test_overlap")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_overlap")
        a_id = sdk.create_entity("object", "Goal A", objectKind="core:goal", status="live")["node"]["id"]
        b_id = sdk.create_entity("object", "Goal B", objectKind="core:goal", status="live")["node"]["id"]
        c_id = sdk.create_entity("object", "Goal C", objectKind="core:goal", status="live")["node"]["id"]
        for idx in range(1, 4):
            graph.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
                params={"sid": f"ov-src-{idx}", "url": f"https://ex.test/ov-{idx}", "nid": b_id},
            )
        should_settle, chal = evaluate_and_record_supersession(
            sdk, b_id, c_id, label="Object",
            extra_sources=[{"id": "ov-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        orig_band = chal["band"]

        r_app = client.post(
            f"/v1/sense-making/supersessions/{a_id}/approve",
            json={"new_id": b_id},
        )
        assert r_app.status_code == 200, r_app.text
        # B's own pending B->C challenge survives while inbound A->B approval locks B.
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.supersessionBand, b.supersessionCandidateId, "
            "       b.supersessionTargetId, coalesce(b.supersessionLockedIn, false)",
            params={"nid": b_id},
        ).result_set == [[orig_band, c_id, a_id, True]]

        # Restoring B while live must fail with 409 and leave C untouched.
        r_live = client.post(
            f"/v1/sense-making/supersessions/{b_id}/restore", json={"reason": "undo"}
        )
        assert r_live.status_code == 409, r_live.text
        c_rows = graph.ro_query(
            "MATCH (c:Object {id:$cid}) RETURN c.supersessionTargetId, c.supersessionBand",
            params={"cid": c_id},
        ).result_set
        assert c_rows == [[b_id, orig_band]]

        # Deprecating B must still reject restore with 409 and leave C untouched.
        graph.query(
            "MATCH (n:Object {id:$nid}) SET n.status = 'deprecated'",
            params={"nid": b_id},
        )
        r_dep = client.post(
            f"/v1/sense-making/supersessions/{b_id}/restore", json={"reason": "undo"}
        )
        assert r_dep.status_code == 409, r_dep.text
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.status", params={"nid": b_id}
        ).result_set == [["deprecated"]]
        assert graph.ro_query(
            "MATCH (c:Object {id:$cid}) RETURN c.supersessionTargetId, c.supersessionBand",
            params={"cid": c_id},
        ).result_set == [[b_id, orig_band]]
    finally:
        orig_close()


def test_post_reject_supersession_rejects_settled_transition_and_preserves_restore_ended_at(
    tmp_path: Path, monkeypatch
) -> None:
    """Late reject on an already-settled open Decision must return HTTP 409 so
    supersessionStampedEndedAt survives and subsequent restore clears synthetic endedAt."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "late_reject.db"), namespace="test_late_reject")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_late_reject")
        old_d = sdk.create_entity("event", "Open Decision Old", eventKind="decision", status="live")["node"]["id"]
        new_d = sdk.create_entity("event", "Open Decision New", eventKind="decision", status="live")["node"]["id"]
        for idx in range(1, 4):
            graph.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
                params={"sid": f"lr-src-{idx}", "url": f"https://ex.test/lr-{idx}", "nid": old_d},
            )
        tid = make_transition_id(old_d, new_d)

        should_settle, _ = evaluate_and_record_supersession(
            sdk, old_d, new_d, label="Event",
            extra_sources=[{"id": "lr-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False

        r_app = client.post(f"/v1/sense-making/supersessions/{tid}/approve", json={})
        assert r_app.status_code == 200, r_app.text

        r_rej = client.post(f"/v1/sense-making/supersessions/{tid}/reject", json={})
        assert r_rej.status_code == 409, r_rej.text

        r_rest = client.post(f"/v1/sense-making/supersessions/{old_d}/restore", json={})
        assert r_rest.status_code == 200, r_rest.text
        rows = graph.ro_query(
            "MATCH (e:Event {id:$nid}) RETURN e.status, e.endedAt",
            params={"nid": old_d},
        ).result_set
        assert rows == [["live", None]]
    finally:
        orig_close()


def test_post_approve_via_legacy_event_id_and_restore_unlocks_successor(
    tmp_path: Path, monkeypatch
) -> None:
    """Approving via dual-key Event secondary eventId canonicalizes both endpoints
    so restoring via canonical id unlocks the successor cleanly."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "legacy_approve.db"), namespace="test_legacy_approve")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_legacy_approve")
        graph.query(
            "CREATE (:Event {id: 'ev-canon-old', eventId: 'ev-legacy-old', "
            "eventKind: 'decision', status: 'live', name: 'Legacy Old Decision'})"
        )
        graph.query(
            "CREATE (:Event {id: 'ev-canon-new', eventId: 'ev-legacy-new', "
            "eventKind: 'decision', status: 'live', name: 'Legacy New Decision'})"
        )

        r_app = client.post(
            "/v1/sense-making/supersessions/ev-legacy-old/approve",
            json={"new_id": "ev-legacy-new"},
        )
        assert r_app.status_code == 200, r_app.text
        assert graph.ro_query(
            "MATCH (e:Event {id:'ev-canon-old'}) RETURN e.supersessionCandidateId"
        ).result_set == [["ev-canon-new"]]

        r_rest = client.post(
            "/v1/sense-making/supersessions/ev-canon-old/restore",
            json={"reason": "undo"},
        )
        assert r_rest.status_code == 200, r_rest.text
        assert graph.ro_query(
            "MATCH (e:Event {id:'ev-canon-old'}) RETURN e.status, e.endedAt"
        ).result_set == [["live", None]]
        assert graph.ro_query(
            "MATCH (e:Event {id:'ev-canon-new'}) "
            "RETURN e.supersessionLockedIn, e.supersessionBand, e.supersessionTargetId"
        ).result_set == [[False, None, None]]
    finally:
        orig_close()


def test_post_reject_preserves_existing_approved_lock_on_predecessor(
    tmp_path: Path, monkeypatch
) -> None:
    """Rejecting a weak challenge B->C must preserve an approved lock on B from A->B."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "keep_lock.db"), namespace="test_keep_lock")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_keep_lock")
        a_id = sdk.create_entity("object", "Goal A", objectKind="core:goal", status="live")["node"]["id"]
        b_id = sdk.create_entity("object", "Goal B", objectKind="core:goal", status="live")["node"]["id"]
        c_id = sdk.create_entity("object", "Goal C", objectKind="core:goal", status="live")["node"]["id"]
        r_app = client.post(
            f"/v1/sense-making/supersessions/{a_id}/approve", json={"new_id": b_id}
        )
        assert r_app.status_code == 200, r_app.text

        should_settle, chal = evaluate_and_record_supersession(
            sdk, b_id, c_id, label="Object",
            extra_sources=[{"id": "kl-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["band"] == "unverified_challenge"

        surv_tid = graph.ro_query(
            "MATCH (a:Object {id:$nid}) RETURN a.supersessionChallengeId",
            params={"nid": a_id},
        ).result_set[0][0]
        assert surv_tid
        r_rej = client.post(f"/v1/sense-making/supersessions/{b_id}/reject", json={})
        assert r_rej.status_code == 200, r_rej.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) RETURN b.supersessionLockedIn, b.status, "
            "b.supersessionBand, b.supersessionTargetId, b.supersessionChallengeId",
            params={"nid": b_id},
        ).result_set == [[True, "live", BAND_SETTLED, a_id, surv_tid]]

        should_settle_again, chal_again = evaluate_and_record_supersession(
            sdk, b_id, c_id, label="Object",
            extra_sources=[{"id": "kl-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle_again is False
        assert chal_again["band"] == "unverified_challenge"
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) RETURN b.status", params={"nid": b_id}
        ).result_set == [["live"]]
    finally:
        orig_close()


def test_post_reject_decides_point_challenger_with_surviving_inbound_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """Keep Previous must still stamp the rejected Point challenger decided/reject
    when that challenger already has another approved inbound predecessor."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "surv_chal.db"), namespace="test_surv_chal")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_surv_chal")
        d_id = sdk.create_entity("point", "Approved D")["node"]["id"]
        c_id = sdk.create_entity("point", "Challenger C")["node"]["id"]
        old_id = sdk.create_entity("point", "Pending Old")["node"]["id"]
        for idx in range(1, 4):
            graph.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
                params={
                    "sid": f"surv-src-{idx}",
                    "url": f"https://ex.test/surv-{idx}",
                    "nid": old_id,
                },
            )
        r_app = client.post(
            f"/v1/sense-making/supersessions/{d_id}/approve", json={"new_id": c_id}
        )
        assert r_app.status_code == 200, r_app.text
        should_settle, chal = evaluate_and_record_supersession(
            sdk, old_id, c_id, label="Point",
            extra_sources=[{"id": "surv-chal", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["band"] == BAND_UNVERIFIED_CHALLENGE
        r_rej = client.post(
            f"/v1/sense-making/supersessions/{old_id}/reject", json={}
        )
        assert r_rej.status_code == 200, r_rej.text
        assert graph.ro_query(
            "MATCH (c:Point {id:$cid}) RETURN c.supersessionTargetId, "
            "c.supersessionLockedIn, c.reviewDecision, c.reviewVerdict",
            params={"cid": c_id},
        ).result_set == [[d_id, True, "decided", "reject"]]
    finally:
        orig_close()


def test_post_reject_refuses_overlapping_pending_challenge_mismatch(
    tmp_path: Path, monkeypatch
) -> None:
    """A pending A->B marker on B must not overwrite B's own pending B->C challenge:
    rejecting B->C succeeds and keeps the inbound A->B successor marker on B."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "ov_pend.db"), namespace="test_ov_pend")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_ov_pend")
        a_id = sdk.create_entity("object", "Goal A", objectKind="core:goal", status="live")["node"]["id"]
        b_id = sdk.create_entity("object", "Goal B", objectKind="core:goal", status="live")["node"]["id"]
        c_id = sdk.create_entity("object", "Goal C", objectKind="core:goal", status="live")["node"]["id"]
        # Lock both A and B (with no sources on B) so both B->C and A->B remain pending.
        graph.query(
            "MATCH (n:Object) WHERE n.id IN $ids SET n.supersessionLockedIn = true",
            params={"ids": [a_id, b_id]},
        )
        s1, _ = evaluate_and_record_supersession(
            sdk, b_id, c_id, label="Object",
            extra_sources=[{"id": "ovp-bc", "sourceKind": "agentSession"}],
        )
        assert s1 is False
        s2, _ = evaluate_and_record_supersession(
            sdk, a_id, b_id, label="Object",
            extra_sources=[{"id": "ovp-ab", "sourceKind": "agentSession"}],
        )
        assert s2 is False

        tid_bc = make_transition_id(b_id, c_id)
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.supersessionBand, b.supersessionCandidateId, "
            "       b.supersessionChallengeId, b.supersessionTargetId",
            params={"nid": b_id},
        ).result_set == [["unverified_challenge", c_id, tid_bc, a_id]]
        r_rej = client.post(f"/v1/sense-making/supersessions/{tid_bc}/reject", json={})
        assert r_rej.status_code == 200, r_rej.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.supersessionBand, b.supersessionCandidateId, b.supersessionTargetId",
            params={"nid": b_id},
        ).result_set == [[None, None, a_id]]
    finally:
        orig_close()


def test_post_approve_legacy_successor_under_canonical_visibility_policy(
    tmp_path: Path, monkeypatch
) -> None:
    """Approving with secondary eventId successor succeeds when canonical IDs are
    admitted and fails with non-leaking 404 when the canonical successor is hidden."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "vis_legacy.db"), namespace="test_vis_legacy")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE (:Event {id: 'ev-canon-old', eventId: 'ev-legacy-old', "
            "eventKind: 'decision', status: 'live', name: 'Old Decision'})"
        )
        graph.query(
            "CREATE (:Event {id: 'ev-canon-new', eventId: 'ev-legacy-new', "
            "eventKind: 'decision', status: 'live', name: 'New Decision'})"
        )
        vis_holder = {"ids": frozenset({"ev-canon-old"})}

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_vis_legacy")
            return scoped, {"can_write": True, "can_promote": True, "can_writeback": True}, _StaticVisibility(vis_holder["ids"])

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_vis_legacy")

        r_hidden = client.post(
            "/v1/sense-making/supersessions/ev-legacy-old/approve",
            json={"new_id": "ev-legacy-new"},
        )
        assert r_hidden.status_code == 404, r_hidden.text
        assert "ev-canon-new" not in r_hidden.text
        assert "ev-legacy-new" not in r_hidden.text

        vis_holder["ids"] = frozenset({"ev-canon-old", "ev-canon-new"})
        r_ok = client.post(
            "/v1/sense-making/supersessions/ev-legacy-old/approve",
            json={"new_id": "ev-legacy-new"},
        )
        assert r_ok.status_code == 200, r_ok.text
    finally:
        orig_close()


def test_direct_evaluate_and_stamp_canonicalize_dual_key_endpoints(tmp_path: Path) -> None:
    """Direct evaluate_and_record_supersession and stamp_settled_supersession must
    persist canonical IDs even when called with secondary eventId aliases (kills M3)."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "m3_canon.db"), namespace="test_m3_canon")
    try:
        proj = sdk._get_proj()
        proj.g.query(
            "CREATE (:Event {id: 'c-old', eventId: 'l-old', eventKind: 'decision', "
            "status: 'live', name: 'Old'})"
        )
        proj.g.query(
            "CREATE (:Event {id: 'c-new', eventId: 'l-new', eventKind: 'decision', "
            "status: 'live', name: 'New'})"
        )
        for idx in range(1, 4):
            proj.g.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n:Event {id:'c-old'}) MERGE (n)-[:references]->(s)",
                params={"sid": f"m3-src-{idx}", "url": f"https://ex.test/m3-{idx}"},
            )
        should_settle, eval_meta = evaluate_and_record_supersession(
            sdk, "l-old", "l-new", label="Event",
            extra_sources=[{"id": "m3-chal", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        canon_tid = make_transition_id("c-old", "c-new")
        assert eval_meta["transition_id"] == canon_tid
        assert proj.g.ro_query(
            "MATCH (e:Event {id:'c-old'}) RETURN e.supersessionCandidateId, e.supersessionChallengeId"
        ).result_set == [["c-new", canon_tid]]
        assert proj.g.ro_query(
            "MATCH (e:Event {id:'c-new'}) RETURN e.supersessionTargetId, e.supersessionChallengeId"
        ).result_set == [["c-old", canon_tid]]

        stamp_settled_supersession(
            proj, "l-old", "l-new",
            {"transition_id": make_transition_id("l-old", "l-new")},
            locked_in=True, actor_id="user-1",
        )
        assert proj.g.ro_query(
            "MATCH (e:Event {id:'c-old'}) RETURN e.supersessionCandidateId, e.supersessionChallengeId"
        ).result_set == [["c-new", canon_tid]]
        assert proj.g.ro_query(
            "MATCH (e:Event {id:'c-new'}) RETURN e.supersessionTargetId, e.supersessionChallengeId"
        ).result_set == [["c-old", canon_tid]]
    finally:
        sdk.close()


def test_restore_and_reject_preserve_unrelated_successor_target(tmp_path: Path) -> None:
    """Restore and reject must never clear nw.supersessionTargetId when nw points at
    a different target X (kills M5)."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "m5_target.db"), namespace="test_m5_target")
    try:
        proj = sdk._get_proj()
        x_id = sdk.create_entity("object", "Target X", objectKind="core:goal", status="live")["node"]["id"]
        old_r = sdk.create_entity("object", "Old Restore", objectKind="core:goal", status="live")["node"]["id"]
        nw_r = sdk.create_entity("object", "Nw Restore", objectKind="core:goal", status="live")["node"]["id"]
        approve_and_lock_in_supersession(sdk, old_r, new_id=nw_r, actor_id="user-1")
        proj.g.query(
            "MATCH (nw:Object {id:$nid}) SET nw.supersessionTargetId = $xid",
            params={"nid": nw_r, "xid": x_id},
        )
        restore_superseded_node(sdk, old_r, actor_id="user-1")
        assert proj.g.ro_query(
            "MATCH (nw:Object {id:$nid}) RETURN nw.supersessionTargetId",
            params={"nid": nw_r},
        ).result_set == [[x_id]]

        old_j = sdk.create_entity("object", "Old Reject", objectKind="core:goal", status="live")["node"]["id"]
        nw_j = sdk.create_entity("object", "Nw Reject", objectKind="core:goal", status="live")["node"]["id"]
        for idx in range(1, 4):
            proj.g.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n:Object {id:$nid}) MERGE (n)-[:references]->(s)",
                params={"sid": f"m5j-{idx}", "url": f"https://ex.test/m5j-{idx}", "nid": old_j},
            )
        s_j, _ = evaluate_and_record_supersession(
            sdk, old_j, nw_j, label="Object",
            extra_sources=[{"id": "m5j-chal", "sourceKind": "agentSession"}],
        )
        assert s_j is False
        proj.g.query(
            "MATCH (nw:Object {id:$nid}) SET nw.supersessionTargetId = $xid",
            params={"nid": nw_j, "xid": x_id},
        )
        reject_supersession_challenge(sdk, old_j, actor_id="user-1")
        assert proj.g.ro_query(
            "MATCH (nw:Object {id:$nid}) RETURN nw.supersessionTargetId",
            params={"nid": nw_j},
        ).result_set == [[x_id]]
    finally:
        sdk.close()


def test_post_approve_alias_collision_does_not_stamp_hidden_event(
    tmp_path: Path, monkeypatch
) -> None:
    """Approving, restoring, evaluating, and rejecting dual-key Events must bind
    strictly to the uniquely resolved node and never touch hidden alias collisions."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "alias_coll.db"), namespace="test_alias_coll")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE (:Event {id: 'ac-old', eventId: 'ac-legacy-old', "
            "eventKind: 'decision', status: 'live', name: 'Old Decision'})"
        )
        graph.query(
            "CREATE (:Event {id: 'ac-new', eventId: 'ac-legacy-new', "
            "eventKind: 'decision', status: 'live', name: 'New Decision'})"
        )
        graph.query(
            "CREATE (:Event {id: 'ac-separate', eventId: 'ac-new', "
            "eventKind: 'decision', status: 'live', name: 'Hidden Separate'})"
        )
        graph.query(
            "CREATE (:Event {id: 'ac-separate-old', eventId: 'ac-old', "
            "eventKind: 'decision', status: 'live', name: 'Hidden Separate Old'})"
        )

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_alias_coll")
            return (
                scoped,
                {"can_write": True, "can_promote": True, "can_writeback": True},
                _StaticVisibility(frozenset({"ac-old", "ac-new"})),
            )

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_alias_coll")

        r_app = client.post(
            "/v1/sense-making/supersessions/ac-legacy-old/approve",
            json={"new_id": "ac-legacy-new"},
        )
        assert r_app.status_code == 200, r_app.text
        assert graph.ro_query(
            "MATCH (e:Event {id:'ac-old'}) RETURN e.status, e.supersessionCandidateId"
        ).result_set == [["superseded", "ac-new"]]
        assert graph.ro_query(
            "MATCH (e:Event {id:'ac-new'}) "
            "RETURN e.supersessionBand, e.supersessionLockedIn, e.supersessionTargetId"
        ).result_set == [[BAND_SETTLED, True, "ac-old"]]
        for hid in ("ac-separate", "ac-separate-old"):
            assert graph.ro_query(
                "MATCH (e:Event {id:$hid}) "
                "RETURN e.status, e.supersessionBand, e.supersessionLockedIn, "
                "       e.supersessionTargetId, e.supersessionCandidateId",
                params={"hid": hid},
            ).result_set == [["live", None, None, None, None]]

        r_rest = client.post(
            "/v1/sense-making/supersessions/ac-old/restore",
            json={"reason": "undo"},
        )
        assert r_rest.status_code == 200, r_rest.text
        assert graph.ro_query(
            "MATCH (e:Event {id:'ac-new'}) "
            "RETURN e.supersessionLockedIn, e.supersessionBand, e.supersessionTargetId"
        ).result_set == [[False, None, None]]
        assert graph.ro_query(
            "MATCH (e:Event {id:'ac-separate'}) "
            "RETURN e.supersessionLockedIn, e.supersessionUpdatedAt"
        ).result_set == [[None, None]]

        graph.query(
            "MATCH (e:Event {id:'ac-old'}) SET e.supersessionLockedIn = true"
        )
        should_settle, chal = evaluate_and_record_supersession(
            sdk,
            "ac-legacy-old",
            "ac-legacy-new",
            label="Event",
            extra_sources=[{"id": "ac-chal-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["band"] == BAND_UNVERIFIED_CHALLENGE
        for hid in ("ac-separate", "ac-separate-old"):
            assert graph.ro_query(
                "MATCH (e:Event {id:$hid}) "
                "RETURN e.status, e.supersessionBand, e.supersessionLockedIn, "
                "       e.supersessionTargetId, e.supersessionCandidateId, "
                "       e.supersessionUpdatedAt",
                params={"hid": hid},
            ).result_set == [["live", None, None, None, None, None]]

        r_rej = client.post(
            "/v1/sense-making/supersessions/ac-old/reject",
            json={},
        )
        assert r_rej.status_code == 200, r_rej.text
        for hid in ("ac-separate", "ac-separate-old"):
            assert graph.ro_query(
                "MATCH (e:Event {id:$hid}) RETURN e.supersessionUpdatedAt",
                params={"hid": hid},
            ).result_set == [[None]]
    finally:
        orig_close()


def test_reverse_order_overlapping_challenges_preserve_outgoing_metadata_on_reject_and_restore(
    tmp_path: Path, monkeypatch
) -> None:
    """Rejecting or restoring an incoming A->B edge must preserve B's outgoing B->C
    challenge metadata (and outgoing settled lock-in) when B owns those shared fields."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "rev_ov.db"), namespace="test_rev_ov")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_rev_ov")

        # Sequence 1: propose A->B, propose B->C, reject A->B, then reject B->C.
        a_id = sdk.create_entity("object", "Rev A", objectKind="core:goal", status="live")["node"]["id"]
        b_id = sdk.create_entity("object", "Rev B", objectKind="core:goal", status="live")["node"]["id"]
        c_id = sdk.create_entity("object", "Rev C", objectKind="core:goal", status="live")["node"]["id"]
        graph.query(
            "MATCH (n:Object) WHERE n.id IN $ids SET n.supersessionLockedIn = true",
            params={"ids": [a_id, b_id]},
        )
        s_ab, _ = evaluate_and_record_supersession(
            sdk, a_id, b_id, label="Object",
            extra_sources=[{"id": "rev-ab", "sourceKind": "agentSession"}],
        )
        assert s_ab is False
        s_bc, _ = evaluate_and_record_supersession(
            sdk, b_id, c_id, label="Object",
            extra_sources=[{"id": "rev-bc", "sourceKind": "agentSession"}],
        )
        assert s_bc is False

        r_rej_ab = client.post(f"/v1/sense-making/supersessions/{a_id}/reject", json={})
        assert r_rej_ab.status_code == 200, r_rej_ab.text
        b_row = graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.supersessionTargetId, b.supersessionBand, "
            "       b.supersessionChallengeId, b.supersessionCandidateId, "
            "       b.supersessionSources",
            params={"nid": b_id},
        ).result_set[0]
        assert b_row[0] is None
        assert b_row[1] == BAND_UNVERIFIED_CHALLENGE
        assert b_row[2] == make_transition_id(b_id, c_id)
        assert b_row[3] == c_id
        assert "rev-bc" in (b_row[4] or "")

        r_rej_bc = client.post(f"/v1/sense-making/supersessions/{b_id}/reject", json={})
        assert r_rej_bc.status_code == 200, r_rej_bc.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) RETURN b.supersessionBand, b.supersessionCandidateId",
            params={"nid": b_id},
        ).result_set == [[None, None]]
        assert graph.ro_query(
            "MATCH (c:Object {id:$nid}) RETURN c.supersessionTargetId, c.supersessionBand",
            params={"nid": c_id},
        ).result_set == [[None, None]]

        # Sequence 2: approve A2->B2, propose B2->C2, restore A2, then reject B2->C2.
        a2_id = sdk.create_entity("object", "Rev2 A", objectKind="core:goal", status="live")["node"]["id"]
        b2_id = sdk.create_entity("object", "Rev2 B", objectKind="core:goal", status="live")["node"]["id"]
        c2_id = sdk.create_entity("object", "Rev2 C", objectKind="core:goal", status="live")["node"]["id"]
        r_app2 = client.post(
            f"/v1/sense-making/supersessions/{a2_id}/approve", json={"new_id": b2_id}
        )
        assert r_app2.status_code == 200, r_app2.text
        s2_bc, _ = evaluate_and_record_supersession(
            sdk, b2_id, c2_id, label="Object",
            extra_sources=[{"id": "rev2-bc", "sourceKind": "agentSession"}],
        )
        assert s2_bc is False

        r_rest2 = client.post(f"/v1/sense-making/supersessions/{a2_id}/restore", json={})
        assert r_rest2.status_code == 200, r_rest2.text
        b2_row = graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.supersessionTargetId, b.supersessionLockedIn, b.supersessionBand, "
            "       b.supersessionChallengeId, b.supersessionCandidateId, "
            "       b.supersessionSources",
            params={"nid": b2_id},
        ).result_set[0]
        assert b2_row[0] is None
        assert b2_row[1] is False
        assert b2_row[2] == BAND_UNVERIFIED_CHALLENGE
        assert b2_row[3] == make_transition_id(b2_id, c2_id)
        assert b2_row[4] == c2_id
        assert "rev2-bc" in (b2_row[5] or "")

        r_rej2_bc = client.post(f"/v1/sense-making/supersessions/{b2_id}/reject", json={})
        assert r_rej2_bc.status_code == 200, r_rej2_bc.text

        # Sequence 3: approve A3->B3, approve B3->C3, restore A3.
        a3_id = sdk.create_entity("object", "Rev3 A", objectKind="core:goal", status="live")["node"]["id"]
        b3_id = sdk.create_entity("object", "Rev3 B", objectKind="core:goal", status="live")["node"]["id"]
        c3_id = sdk.create_entity("object", "Rev3 C", objectKind="core:goal", status="live")["node"]["id"]
        assert client.post(
            f"/v1/sense-making/supersessions/{a3_id}/approve", json={"new_id": b3_id}
        ).status_code == 200
        assert client.post(
            f"/v1/sense-making/supersessions/{b3_id}/approve", json={"new_id": c3_id}
        ).status_code == 200

        r_rest3 = client.post(f"/v1/sense-making/supersessions/{a3_id}/restore", json={})
        assert r_rest3.status_code == 200, r_rest3.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$nid}) "
            "RETURN b.status, b.supersessionTargetId, b.supersessionLockedIn, "
            "       b.supersessionBand, b.supersessionChallengeId, "
            "       b.supersessionCandidateId",
            params={"nid": b3_id},
        ).result_set == [[
            "superseded",
            None,
            True,
            BAND_SETTLED,
            make_transition_id(b3_id, c3_id),
            c3_id,
        ]]
    finally:
        orig_close()


def test_post_restore_refuses_stale_transition_and_enforces_current_successor_visibility(
    tmp_path: Path, monkeypatch
) -> None:
    """Restore and reject routes must admit the actual current canonical successor
    and preserve supplied transition identity so stale requests cannot bypass
    visibility checks or unlock a hidden successor."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "stale_vis.db"), namespace="test_stale_vis")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        old_id = sdk.create_entity("object", "Stale Old", objectKind="core:goal", status="live")["node"]["id"]
        new_id = sdk.create_entity("object", "Stale New", objectKind="core:goal", status="live")["node"]["id"]
        stale_id = sdk.create_entity("object", "Stale Alt", objectKind="core:goal", status="live")["node"]["id"]
        approve_and_lock_in_supersession(sdk, old_id, new_id=new_id, actor_id="user-1")

        vis_holder = {"ids": frozenset({old_id, stale_id})}

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_stale_vis")
            return (
                scoped,
                {"can_write": True, "can_promote": True, "can_writeback": True},
                _StaticVisibility(vis_holder["ids"]),
            )

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_stale_vis")

        # Hidden actual successor: both /old/restore and /sup__old__stale/restore return 404.
        for path in (
            f"/v1/sense-making/supersessions/{old_id}/restore",
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, stale_id)}/restore",
        ):
            resp = client.post(path, json={"reason": "try"})
            assert resp.status_code == 404, resp.text
            assert new_id not in resp.text
            assert graph.ro_query(
                "MATCH (o:Object {id:$oid}) RETURN o.status", params={"oid": old_id}
            ).result_set == [["superseded"]]
            assert graph.ro_query(
                "MATCH (n:Object {id:$nid}) RETURN n.supersessionLockedIn, n.supersessionTargetId",
                params={"nid": new_id},
            ).result_set == [[True, old_id]]

        # Visible actual successor: stale transition ID returns 409 without mutating or leaking.
        vis_holder["ids"] = frozenset({old_id, new_id, stale_id})
        r_stale = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, stale_id)}/restore",
            json={"reason": "stale"},
        )
        assert r_stale.status_code == 409, r_stale.text
        assert new_id not in r_stale.text
        assert graph.ro_query(
            "MATCH (o:Object {id:$oid}) RETURN o.status", params={"oid": old_id}
        ).result_set == [["superseded"]]
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.supersessionLockedIn, n.supersessionTargetId",
            params={"nid": new_id},
        ).result_set == [[True, old_id]]

        # Matching transition ID restores cleanly.
        r_ok = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, new_id)}/restore",
            json={"reason": "undo"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert graph.ro_query(
            "MATCH (o:Object {id:$oid}) RETURN o.status", params={"oid": old_id}
        ).result_set == [["live"]]
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) RETURN n.supersessionLockedIn, n.supersessionTargetId",
            params={"nid": new_id},
        ).result_set == [[False, None]]

        # Reject parity: stale transition ID with hidden active successor returns 404.
        graph.query(
            "MATCH (o:Object {id:$oid}) SET o.supersessionLockedIn = true",
            params={"oid": old_id},
        )
        should_settle, chal = evaluate_and_record_supersession(
            sdk,
            old_id,
            new_id,
            label="Object",
            extra_sources=[{"id": "sr-chal", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        vis_holder["ids"] = frozenset({old_id, stale_id})
        r_rej = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, stale_id)}/reject",
            json={"reason": "stale"},
        )
        assert r_rej.status_code == 404, r_rej.text
        assert new_id not in r_rej.text
        assert graph.ro_query(
            "MATCH (o:Object {id:$oid}) RETURN o.supersessionChallengeId, o.supersessionCandidateId",
            params={"oid": old_id},
        ).result_set == [[chal["transition_id"], new_id]]

        # Approve parity: stale transition ID with hidden active successor returns 404;
        # when the active successor is visible it returns 409.
        r_app_hid = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, stale_id)}/approve",
            json={"reason": "stale"},
        )
        assert r_app_hid.status_code == 404, r_app_hid.text
        assert new_id not in r_app_hid.text
        vis_holder["ids"] = frozenset({old_id, new_id, stale_id})
        r_app_vis = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(old_id, stale_id)}/approve",
            json={"reason": "stale"},
        )
        assert r_app_vis.status_code == 409, r_app_vis.text
        assert new_id not in r_app_vis.text
    finally:
        orig_close()


def test_post_restore_refuses_explicit_transition_when_candidate_metadata_absent(
    tmp_path: Path, monkeypatch
) -> None:
    """When supersessionCandidateId is absent (e.g. update_knowledge with
    status='superseded'), an explicit restore naming an unrelated object must
    return sanitized 409 before mutating either node, while predecessor-only
    restore still succeeds cleanly."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "no_cand.db"), namespace="test_no_cand")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_no_cand")
        old_id = sdk.create_entity("object", "Legacy Old", objectKind="core:goal", status="live")["node"]["id"]
        other_id = sdk.create_entity("object", "Unrelated Obj", objectKind="core:goal", status="live")["node"]["id"]
        sdk.update_knowledge(old_id, status="superseded", supersededBy="New policy")

        tid = make_transition_id(old_id, other_id)
        resp = client.post(
            f"/v1/sense-making/supersessions/{tid}/restore",
            json={"reason": "explicit"},
        )
        assert resp.status_code == 409, resp.text
        assert other_id not in resp.text
        assert graph.ro_query(
            "MATCH (o:Object {id:$oid}) RETURN o.status, o.supersededBy",
            params={"oid": old_id},
        ).result_set == [["superseded", "New policy"]]
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) "
            "RETURN n.supersessionLockedIn, n.supersessionUpdatedAt, n.supersessionTargetId",
            params={"nid": other_id},
        ).result_set == [[None, None, None]]

        with pytest.raises(ValueError, match="does not match the current candidate"):
            restore_superseded_node(sdk, tid)

        r_ok = client.post(
            f"/v1/sense-making/supersessions/{old_id}/restore",
            json={"reason": "undo"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["previous_successor_id"] is None
        assert graph.ro_query(
            "MATCH (o:Object {id:$oid}) RETURN o.status", params={"oid": old_id}
        ).result_set == [["live"]]
        assert graph.ro_query(
            "MATCH (n:Object {id:$nid}) "
            "RETURN n.supersessionLockedIn, n.supersessionUpdatedAt",
            params={"nid": other_id},
        ).result_set == [[None, None]]
    finally:
        orig_close()


def test_post_reject_clears_pending_challenge_on_invalidated_point(
    tmp_path: Path, monkeypatch
) -> None:
    """A Point invalidated by CORRECTS (outdated=true, status='live') can carry a
    pending contested supersession challenge; Keep Previous must clear it while
    leaving the invalidation (status, outdated, CORRECTS edge) intact."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "inv_reject.db"), namespace="test_inv_reject")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_inv_reject")
        p_id = sdk.create_entity("point", "Invalidated claim")["node"]["id"]
        b_id = sdk.create_entity("point", "Correcting claim")["node"]["id"]
        c_id = sdk.create_entity("point", "Challenger claim")["node"]["id"]
        sdk.update_knowledge(
            p_id, invalid_at="2025-01-01T00:00:00Z", corrected_by_id=b_id
        )
        for idx in range(1, 4):
            graph.query(
                "MERGE (s:Source {id: $sid}) "
                "SET s.url = $url, s.credibilityTier = 'T1', s.sourceKind = 'document' "
                "WITH s MATCH (n {id: $nid}) MERGE (n)-[:references]->(s)",
                params={
                    "sid": f"inv-src-{idx}",
                    "url": f"https://ex.test/inv-{idx}",
                    "nid": p_id,
                },
            )
        should_settle, chal = evaluate_and_record_supersession(
            sdk, p_id, c_id, label="Point",
            extra_sources=[{"id": "inv-chal", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["band"] == BAND_UNVERIFIED_CHALLENGE

        r = client.post(
            f"/v1/sense-making/supersessions/{p_id}/reject", json={"reason": "keep"}
        )
        assert r.status_code == 200, r.text
        assert graph.ro_query(
            "MATCH (p:Point {id:$pid}) RETURN p.status, p.outdated, "
            "p.supersessionBand, p.supersessionCandidateId",
            params={"pid": p_id},
        ).result_set == [["live", True, None, None]]
        assert graph.ro_query(
            "MATCH (:Point)-[r:CORRECTS]->(p:Point {id:$i}) RETURN count(r)",
            params={"i": p_id},
        ).result_set == [[1]]
        # A repeat Keep Previous on the now-decided point is refused (409), not a no-op 200.
        r_again = client.post(
            f"/v1/sense-making/supersessions/{p_id}/reject", json={}
        )
        assert r_again.status_code == 409, r_again.text
        assert graph.ro_query(
            "MATCH (p:Point {id:$pid}) RETURN p.status, p.outdated, "
            "p.supersessionBand, p.supersessionCandidateId",
            params={"pid": p_id},
        ).result_set == [["live", True, None, None]]
    finally:
        orig_close()


def test_literal_sup2_shaped_node_id_beats_v2_transition_parsing(
    tmp_path: Path, monkeypatch
) -> None:
    """An empty-body restore of a node whose literal id looks like a sup2.
    transition id must restore that node, not the decoded pair."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "sup2_literal.db"), namespace="test_sup2_literal")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_sup2_literal")
        graph.query(
            "CREATE (a:Point {id:'a_', content:'Decoded old', status:'live'}), "
            "(b:Point {id:'b', content:'Decoded new', status:'live'})"
        )
        literal_id = make_transition_id("a_", "b")
        assert literal_id.startswith("sup2.")
        graph.query(
            "CREATE (:Point {id:$id, content:'Literal node', status:'superseded', "
            "supersededBy:'Real successor'})",
            params={"id": literal_id},
        )
        r = client.post(
            f"/v1/sense-making/supersessions/{literal_id}/restore", json={}
        )
        assert r.status_code == 200, r.text
        assert r.json()["old_id"] == literal_id
        rows = graph.ro_query(
            "MATCH (p:Point {id:$lit}), (a:Point {id:'a_'}) RETURN p.status, a.status",
            params={"lit": literal_id},
        ).result_set
        assert rows == [["live", "live"]]
    finally:
        orig_close()


def test_restore_point_with_second_inbound_corrects_keeps_invalidation(
    tmp_path: Path,
) -> None:
    """Restoring a Point deletes only the successor's CORRECTS edge; an independent
    invalidating CORRECTS edge keeps the restored Point outdated and its windows."""
    sdk = TortoiseSDK(
        db_path=str(tmp_path / "selective_corrects.db"), namespace="test_selective_corrects"
    )
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        p_id = sdk.create_entity("point", "Superseded claim")["node"]["id"]
        q_id = sdk.create_entity("point", "Successor claim")["node"]["id"]
        r_id = sdk.create_entity("point", "Independent invalidation")["node"]["id"]
        sdk.supersede_knowledge(p_id, q_id)
        graph.query(
            "MATCH (rp:Point {id:$r}), (pp:Point {id:$p}) "
            "MERGE (rp)-[:CORRECTS]->(pp)",
            params={"r": r_id, "p": p_id},
        )
        before = graph.ro_query(
            "MATCH (p:Point {id:$p}) RETURN properties(p)", params={"p": p_id}
        ).result_set[0][0]

        restore_superseded_node(sdk, p_id, actor_id="u1")

        after = graph.ro_query(
            "MATCH (p:Point {id:$p}) RETURN properties(p)", params={"p": p_id}
        ).result_set[0][0]
        assert after.get("status") == "live"
        assert after.get("outdated") is True
        assert after.get("supersededBy") is None
        assert after.get("supersessionBand") is None
        assert after.get("supersessionCandidateId") is None
        assert after.get("supersessionChallengeId") is None
        assert after.get("expiredAt") == before.get("expiredAt")
        assert after.get("validTo") == before.get("validTo")
        edges = graph.ro_query(
            "MATCH (src:Point)-[:CORRECTS]->(p:Point {id:$p}) "
            "RETURN collect(src.id)",
            params={"p": p_id},
        ).result_set[0][0]
        assert edges == [r_id]
        q_props = graph.ro_query(
            "MATCH (q:Point {id:$q}) RETURN q.supersessionTargetId, q.supersessionBand",
            params={"q": q_id},
        ).result_set[0]
        assert q_props == [None, None]
    finally:
        orig_close()


def test_transition_shaped_canonical_id_cannot_redirect_supersession_routes_to_hidden_nodes(
    tmp_path: Path, monkeypatch
) -> None:
    """A canonical predecessor ID shaped like ``sup__hidden__other`` must never
    be reparsed through the transition parser after authorization."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "trans_shaped.db"), namespace="test_trans_shaped")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE "
            "(:Event {id:'hidden', eventId:'hiddenalias', name:'Hidden Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'other', eventId:'otheralias', name:'Other Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'sup__hidden__other', eventId:'public', name:'Public Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'vis-succ', eventId:'vis-succ-alias', name:'Visible Successor', eventKind:'decision', status:'live'})"
        )

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_trans_shaped")
            return (
                scoped,
                {"can_write": True, "can_promote": True, "can_writeback": True},
                _StaticVisibility(frozenset({"sup__hidden__other", "vis-succ"})),
            )

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_trans_shaped")

        # 1. Approve on 'public' must not touch 'hidden' or 'other'.
        r_app = client.post("/v1/sense-making/supersessions/public/approve", json={})
        assert r_app.status_code == 422, r_app.text
        assert graph.ro_query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN h.status, o.supersessionLockedIn"
        ).result_set == [["live", None]]

        # 2. Restore on 'public' must not touch superseded 'hidden' or locked 'other'.
        graph.query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "SET h.status = 'superseded', h.supersessionCandidateId = 'other', "
            "    h.supersessionBand = 'settled', h.supersessionChallengeId = 'sup__hidden__other', "
            "    o.supersessionLockedIn = true, o.supersessionTargetId = 'hidden'"
        )
        r_res = client.post("/v1/sense-making/supersessions/public/restore", json={})
        assert r_res.status_code == 409, r_res.text
        assert graph.ro_query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN h.status, o.supersessionLockedIn, o.supersessionTargetId"
        ).result_set == [["superseded", True, "hidden"]]

        # 3. Reject on 'public' must not remove pending 'hidden -> other' challenge.
        graph.query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "SET h.status = 'live', h.supersessionBand = 'unverified_challenge', "
            "    h.supersessionCandidateId = 'other', h.supersessionChallengeId = 'sup__hidden__other', "
            "    o.supersessionLockedIn = false, o.supersessionTargetId = 'hidden'"
        )
        r_rej = client.post("/v1/sense-making/supersessions/public/reject", json={})
        assert r_rej.status_code == 409, r_rej.text
        assert graph.ro_query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN h.supersessionBand, h.supersessionCandidateId, o.supersessionTargetId"
        ).result_set == [["unverified_challenge", "other", "hidden"]]

        # 4. Positive control: approving and restoring 'public' with a visible
        # successor operates strictly on 'sup__hidden__other' and 'vis-succ'.
        r_ok = client.post(
            "/v1/sense-making/supersessions/public/approve",
            json={"new_id": "vis-succ"},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert graph.ro_query(
            "MATCH (p:Event {id:'sup__hidden__other'}), (v:Event {id:'vis-succ'}), "
            "      (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN p.status, v.supersessionLockedIn, h.supersessionBand, "
            "       h.supersessionCandidateId, o.supersessionTargetId"
        ).result_set == [["superseded", True, "unverified_challenge", "other", "hidden"]]

        r_undo = client.post("/v1/sense-making/supersessions/public/restore", json={})
        assert r_undo.status_code == 200, r_undo.text
        assert graph.ro_query(
            "MATCH (p:Event {id:'sup__hidden__other'}), (v:Event {id:'vis-succ'}), "
            "      (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN p.status, v.supersessionLockedIn, h.supersessionBand, "
            "       h.supersessionCandidateId, o.supersessionTargetId"
        ).result_set == [["live", False, "unverified_challenge", "other", "hidden"]]
    finally:
        orig_close()


def test_hidden_predecessor_alias_404_never_leaks_canonical_id(
    tmp_path: Path, monkeypatch
) -> None:
    """Hidden predecessor aliases must return the exact same sanitized 404 body
    as an unknown identifier across approve, reject, and restore routes."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "hidden_alias.db"), namespace="test_hidden_alias")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE "
            "(:Event {id:'private-canonical', eventId:'known-alias', name:'Private Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'vis', eventId:'vis-alias', name:'Visible Decision', eventKind:'decision', status:'live'})"
        )

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_hidden_alias")
            return (
                scoped,
                {"can_write": True, "can_promote": True, "can_writeback": True},
                _StaticVisibility(frozenset({"vis"})),
            )

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_hidden_alias")

        for ident in ("known-alias", "sup__known-alias__vis"):
            for action in ("approve", "reject", "restore"):
                resp = client.post(
                    f"/v1/sense-making/supersessions/{ident}/{action}",
                    json={},
                )
                assert resp.status_code == 404, f"{ident}/{action}: {resp.text}"
                assert "private-canonical" not in resp.text
                assert resp.json()["detail"] == f"Entity not found: {ident!r}"

        r_unk = client.post("/v1/sense-making/supersessions/unknown-alias/restore", json={})
        assert r_unk.status_code == 404, r_unk.text
        assert r_unk.json()["detail"] == "Entity not found: 'unknown-alias'"

        r_succ = client.post(
            "/v1/sense-making/supersessions/vis/approve",
            json={"new_id": "known-alias"},
        )
        assert r_succ.status_code == 404, r_succ.text
        assert "private-canonical" not in r_succ.text
        assert r_succ.json()["detail"] == "Entity not found: 'vis'"
    finally:
        orig_close()


def test_transition_shaped_canonical_id_direct_dashboard_actions_and_v2_transition_id(
    tmp_path: Path, monkeypatch
) -> None:
    """Direct dashboard actions on a transition-shaped canonical ID must resolve
    the literal node first (never split into another pair), and generated
    transition IDs must use unambiguous ``sup2.`` encoding."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "v2_tid.db"), namespace="test_v2_tid")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        graph.query(
            "CREATE "
            "(:Event {id:'hidden', eventId:'hiddenalias', name:'Hidden Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'other', eventId:'otheralias', name:'Other Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'sup__hidden__other', eventId:'public', name:'Public Decision', eventKind:'decision', status:'live'}), "
            "(:Event {id:'vis-succ', eventId:'vis-succ-alias', name:'Visible Successor', eventKind:'decision', status:'live'})"
        )
        vis_holder = {
            "ids": frozenset({"hidden", "other", "sup__hidden__other", "vis-succ"})
        }

        async def _vis_auth(org, _mode, _op, graph_id=None):
            scoped = dict(org)
            scoped.setdefault("namespace", "test_v2_tid")
            return (
                scoped,
                {"can_write": True, "can_promote": True, "can_writeback": True},
                _StaticVisibility(vis_holder["ids"]),
            )

        monkeypatch.setattr(smr, "_authorize_workspace_access", _vis_auth)
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_v2_tid")

        approve_and_lock_in_supersession(sdk, "hidden", new_id="other", actor_id="u1")
        approve_and_lock_in_supersession(sdk, "public", new_id="vis-succ", actor_id="u1")

        # 1. All-visible direct restore hits 'sup__hidden__other', leaving 'hidden -> other' untouched.
        r_mismatch = client.post(
            "/v1/sense-making/supersessions/sup__hidden__other/restore",
            json={"old_id": "hidden"},
        )
        assert r_mismatch.status_code == 404, r_mismatch.text
        r_mismatch_pair = client.post(
            "/v1/sense-making/supersessions/sup__hidden__other/restore",
            json={"old_id": "hidden", "new_id": "other"},
        )
        assert r_mismatch_pair.status_code == 404, r_mismatch_pair.text
        assert graph.ro_query(
            "MATCH (h:Event {id:'hidden'}), (p:Event {id:'sup__hidden__other'}) "
            "RETURN h.status, p.status"
        ).result_set == [["superseded", "superseded"]]
        r_res = client.post(
            "/v1/sense-making/supersessions/sup__hidden__other/restore",
            json={},
        )
        assert r_res.status_code == 200, r_res.text
        assert r_res.json()["old_id"] == "sup__hidden__other"
        assert graph.ro_query(
            "MATCH (h:Event {id:'hidden'}), (o:Event {id:'other'}), "
            "      (p:Event {id:'sup__hidden__other'}), (v:Event {id:'vis-succ'}) "
            "RETURN h.status, o.supersessionLockedIn, p.status, v.supersessionLockedIn"
        ).result_set == [["superseded", True, "live", False]]

        # 2. Restricted-visibility direct restore & explicit old_id body both succeed.
        approve_and_lock_in_supersession(sdk, "public", new_id="vis-succ", actor_id="u1")
        vis_holder["ids"] = frozenset({"sup__hidden__other", "vis-succ"})
        r_res_vis = client.post(
            "/v1/sense-making/supersessions/sup__hidden__other/restore",
            json={},
        )
        assert r_res_vis.status_code == 200, r_res_vis.text
        assert r_res_vis.json()["old_id"] == "sup__hidden__other"

        approve_and_lock_in_supersession(sdk, "public", new_id="vis-succ", actor_id="u1")
        r_res_exp = client.post(
            "/v1/sense-making/supersessions/sup__hidden__other/restore",
            json={"old_id": "sup__hidden__other"},
        )
        assert r_res_exp.status_code == 200, r_res_exp.text
        assert r_res_exp.json()["old_id"] == "sup__hidden__other"

        # 3. Generated transition IDs use unambiguous sup2. encoding across reject & approve.
        for idx in range(1, 4):
            graph.query(
                "MERGE (src:Source {id:$sid}) "
                "SET src.url=$url, src.credibilityTier='T1', src.sourceKind='document' "
                "WITH src MATCH (n:Event {id:'sup__hidden__other'}) MERGE (n)-[:references]->(src)",
                params={"sid": f"v2-t1-{idx}", "url": f"https://ex.test/v2-t1-{idx}"},
            )
        should_settle, chal = evaluate_and_record_supersession(
            sdk,
            "sup__hidden__other",
            "vis-succ",
            label="Event",
            extra_sources=[{"id": "v2-src-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False
        assert chal["transition_id"].startswith("sup2."), chal["transition_id"]
        wrong_tid = make_transition_id("sup__hidden__other", "other")
        r_wrong_hidden = client.post(
            f"/v1/sense-making/supersessions/{wrong_tid}/approve",
            json={"old_id": "sup__hidden__other"},
        )
        assert r_wrong_hidden.status_code == 404, r_wrong_hidden.text
        vis_holder["ids"] = frozenset({"sup__hidden__other", "vis-succ", "other"})
        r_wrong_omit = client.post(
            f"/v1/sense-making/supersessions/{wrong_tid}/approve",
            json={"old_id": "sup__hidden__other"},
        )
        assert r_wrong_omit.status_code == 409, r_wrong_omit.text
        r_wrong_override = client.post(
            f"/v1/sense-making/supersessions/{wrong_tid}/approve",
            json={"old_id": "sup__hidden__other", "new_id": "vis-succ"},
        )
        assert r_wrong_override.status_code == 404, r_wrong_override.text
        vis_holder["ids"] = frozenset({"sup__hidden__other", "vis-succ"})
        assert graph.ro_query(
            "MATCH (p:Event {id:'sup__hidden__other'}) RETURN p.status"
        ).result_set == [["live"]]
        r_rej = client.post(
            f"/v1/sense-making/supersessions/{chal['transition_id']}/reject",
            json={},
        )
        assert r_rej.status_code == 200, r_rej.text

        should_settle2, chal2 = evaluate_and_record_supersession(
            sdk,
            "sup__hidden__other",
            "vis-succ",
            label="Event",
            extra_sources=[{"id": "v2-src-2", "sourceKind": "agentSession"}],
        )
        assert should_settle2 is False
        assert chal2["transition_id"].startswith("sup2.")
        r_app = client.post(
            f"/v1/sense-making/supersessions/{chal2['transition_id']}/approve",
            json={},
        )
        assert r_app.status_code == 200, r_app.text
        assert graph.ro_query(
            "MATCH (p:Event {id:'sup__hidden__other'}), (v:Event {id:'vis-succ'}), "
            "      (h:Event {id:'hidden'}), (o:Event {id:'other'}) "
            "RETURN p.status, v.supersessionLockedIn, h.status, o.supersessionLockedIn"
        ).result_set == [["superseded", True, "superseded", True]]
    finally:
        orig_close()


def test_approve_route_refuses_settled_object_and_invalidated_point_with_409(
    tmp_path: Path, monkeypatch
) -> None:
    """Route-level approve must return 409 without mutating state for both an
    already-superseded Object and a live invalidated Point (outdated=true)."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "app_409.db"), namespace="test_app_409")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_app_409")

        a = sdk.create_entity("object", "Obj A", objectKind="core:goal", status="live")["node"]["id"]
        b = sdk.create_entity("object", "Obj B", objectKind="core:goal", status="live")["node"]["id"]
        c = sdk.create_entity("object", "Obj C", objectKind="core:goal", status="live")["node"]["id"]
        approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u1")

        r_stale_obj = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(a, c)}/approve",
            json={},
        )
        assert r_stale_obj.status_code == 409, r_stale_obj.text
        assert graph.ro_query(
            "MATCH (a:Object {id:$a}), (c:Object {id:$c}) "
            "RETURN a.supersededBy, a.supersessionCandidateId, "
            "       c.supersessionLockedIn, c.supersessionTargetId",
            params={"a": a, "c": c},
        ).result_set == [["Obj B", b, None, None]]

        p = sdk.create_entity("point", "Point P")["node"]["id"]
        q = sdk.create_entity("point", "Point Q")["node"]["id"]
        r = sdk.create_entity("point", "Point R")["node"]["id"]
        s = sdk.create_entity("point", "Point S")["node"]["id"]
        sdk.update_knowledge(p, invalid_at="2025-01-01T00:00:00Z", corrected_by_id=q)
        for idx in range(1, 4):
            graph.query(
                "MERGE (src:Source {id:$sid}) "
                "SET src.url=$url, src.credibilityTier='T1', src.sourceKind='document' "
                "WITH src MATCH (n {id:$nid}) MERGE (n)-[:references]->(src)",
                params={"sid": f"p409-s-{idx}", "url": f"https://ex.test/p409-{idx}", "nid": p},
            )
        should_settle, _ = evaluate_and_record_supersession(
            sdk, p, r, label="Point",
            extra_sources=[{"id": "p409-chal", "sourceKind": "agentSession"}],
        )
        assert should_settle is False

        r_mis = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(p, s)}/approve",
            json={},
        )
        assert r_mis.status_code == 409, r_mis.text
        r_match = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id(p, r)}/approve",
            json={},
        )
        assert r_match.status_code == 409, r_match.text
        assert graph.ro_query(
            "MATCH (p:Point {id:$p}) RETURN p.status, p.outdated, p.supersessionCandidateId",
            params={"p": p},
        ).result_set == [["live", True, r]]
        assert graph.ro_query(
            "MATCH (:Point {id:$q})-[e:CORRECTS]->(:Point {id:$p}) RETURN count(e)",
            params={"q": q, "p": p},
        ).result_set == [[1]]
        r_rest_inv = client.post(
            f"/v1/sense-making/supersessions/{p}/restore",
            json={},
        )
        assert r_rest_inv.status_code == 409, r_rest_inv.text
    finally:
        orig_close()


def test_restoring_second_inbound_transition_preserves_existing_approved_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """When both A->B and D->B are approved, restoring D must keep B locked and
    re-point its inbound target back to A until A itself is restored."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "multi_in.db"), namespace="test_multi_in")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_multi_in")
        a = sdk.create_entity("object", "Multi A", objectKind="core:goal", status="live")["node"]["id"]
        b = sdk.create_entity("object", "Multi B", objectKind="core:goal", status="live")["node"]["id"]
        c = sdk.create_entity("object", "Multi C", objectKind="core:goal", status="live")["node"]["id"]
        d = sdk.create_entity("object", "Multi D", objectKind="core:goal", status="live")["node"]["id"]

        # 1. Approve A -> B.
        approve_and_lock_in_supersession(sdk, a, new_id=b, actor_id="u1")

        # 2. Record weak B -> C challenge (must stay pending under A's lock).
        should_settle, chal = evaluate_and_record_supersession(
            sdk, b, c, label="Object",
            extra_sources=[{"id": "mi-weak-1", "sourceKind": "agentSession"}],
        )
        assert should_settle is False

        # 3. Approve D -> B, then restore D; B must stay locked targeting A.
        approve_and_lock_in_supersession(sdk, d, new_id=b, actor_id="u1")
        r_rest_d = client.post(f"/v1/sense-making/supersessions/{d}/restore", json={})
        assert r_rest_d.status_code == 200, r_rest_d.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$b}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId, b.supersessionCandidateId",
            params={"b": b},
        ).result_set == [[True, a, c]]

        # 4. Reject B -> C; B must remain locked targeting A.
        r_rej = client.post(
            f"/v1/sense-making/supersessions/{chal['transition_id']}/reject",
            json={},
        )
        assert r_rej.status_code == 200, r_rej.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$b}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId",
            params={"b": b},
        ).result_set == [[True, a]]

        # 5. Equivalent weak B -> C challenge must still stay pending.
        should_settle2, _ = evaluate_and_record_supersession(
            sdk, b, c, label="Object",
            extra_sources=[{"id": "mi-weak-2", "sourceKind": "agentSession"}],
        )
        assert should_settle2 is False

        # 5b. Evaluating and rejecting an overlapping E -> B pending challenge while
        # A -> B is locked in must preserve B's lock and target pointing at A.
        e = sdk.create_entity("object", "Multi E", objectKind="core:goal", status="live")["node"]["id"]
        for idx in range(1, 4):
            graph.query(
                "MERGE (src:Source {id:$sid}) "
                "SET src.url=$url, src.credibilityTier='T1', src.sourceKind='document' "
                "WITH src MATCH (n:Object {id:$nid}) MERGE (n)-[:references]->(src)",
                params={"sid": f"mi-e-t1-{idx}", "url": f"https://ex.test/mi-e-{idx}", "nid": e},
            )
        should_settle_eb, chal_eb = evaluate_and_record_supersession(
            sdk, e, b, label="Object",
            extra_sources=[{"id": "mi-eb-weak", "sourceKind": "agentSession"}],
        )
        assert should_settle_eb is False
        assert graph.ro_query(
            "MATCH (b:Object {id:$b}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId",
            params={"b": b},
        ).result_set == [[True, a]]
        r_rej_eb = client.post(
            f"/v1/sense-making/supersessions/{chal_eb['transition_id']}/reject",
            json={},
        )
        assert r_rej_eb.status_code == 200, r_rej_eb.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$b}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId",
            params={"b": b},
        ).result_set == [[True, a]]

        # 6. Restoring A finally unlocks B.
        r_rest_a = client.post(f"/v1/sense-making/supersessions/{a}/restore", json={})
        assert r_rest_a.status_code == 200, r_rest_a.text
        assert graph.ro_query(
            "MATCH (b:Object {id:$b}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId",
            params={"b": b},
        ).result_set == [[False, None]]
    finally:
        orig_close()


def test_r9_transition_boundary_collisions_legacy_reject_and_lock_invariants(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression coverage for PR #17296 R9 findings:
    - single-underscore boundary collisions emit unambiguous ``sup2.`` IDs;
    - approving a pending-outgoing successor locks it while keeping its challenge;
    - alias collisions cannot fabricate an unrelated surviving inbound lock;
    - previously stored legacy ``sup__`` challenges remain rejectable;
    - chain restore and auto-settlement preserve an existing approved inbound lock."""
    sdk = TortoiseSDK(db_path=str(tmp_path / "r9_invar.db"), namespace="test_r9_invar")
    orig_close = sdk.close
    try:
        graph = sdk._get_proj().g
        client = _make_supersession_test_client(sdk, monkeypatch, namespace="test_r9_invar")

        # 1. P1-2: ("a_", "b") vs ("a", "_b") must not collide.
        tid_left = make_transition_id("a_", "b")
        tid_right = make_transition_id("a", "_b")
        assert tid_left != tid_right
        assert tid_left.startswith("sup2.") and tid_right.startswith("sup2.")
        assert parse_transition_id(tid_left) == ("a_", "b")
        assert parse_transition_id(tid_right) == ("a", "_b")
        graph.query(
            "CREATE (:Event {id:'a_', name:'A Underscore', eventKind:'decision', status:'live'}), "
            "(:Event {id:'a', name:'A Plain', eventKind:'decision', status:'live'}), "
            "(:Event {id:'b', name:'B Plain', eventKind:'decision', status:'live'}), "
            "(:Event {id:'_b', name:'Underscore B', eventKind:'decision', status:'live'})"
        )
        r_bound = client.post(f"/v1/sense-making/supersessions/{tid_left}/approve", json={})
        assert r_bound.status_code == 200, r_bound.text
        assert graph.ro_query(
            "MATCH (a1:Event {id:'a_'}), (a2:Event {id:'a'}) "
            "RETURN a1.status, a2.status"
        ).result_set == [["superseded", "live"]]

        # 2. P1-3: Approving A -> B when B has a pending B -> C challenge locks B
        # while preserving B -> C, and rejecting B -> C keeps B locked targeting A.
        graph.query(
            "CREATE (:Event {id:'la', name:'LA', eventKind:'decision', status:'live'}), "
            "(:Event {id:'lb', name:'LB', eventKind:'decision', status:'live'}), "
            "(:Event {id:'lc', name:'LC', eventKind:'decision', status:'live'})"
        )
        for idx in range(1, 4):
            graph.query(
                "MERGE (src:Source {id:$sid}) "
                "SET src.url=$url, src.credibilityTier='T1', src.sourceKind='document' "
                "WITH src MATCH (n:Event {id:'lb'}) MERGE (n)-[:references]->(src)",
                params={"sid": f"lb-t1-{idx}", "url": f"https://ex.test/lb-t1-{idx}"},
            )
        s_bc, chal_bc = evaluate_and_record_supersession(
            sdk, "lb", "lc", label="Event",
            extra_sources=[{"id": "lb-weak", "sourceKind": "agentSession"}],
        )
        assert s_bc is False
        r_ab = client.post(
            f"/v1/sense-making/supersessions/{make_transition_id('la', 'lb')}/approve",
            json={},
        )
        assert r_ab.status_code == 200, r_ab.text
        assert graph.ro_query(
            "MATCH (b:Event {id:'lb'}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId, b.supersessionCandidateId"
        ).result_set == [[True, "la", "lc"]]
        r_rej_bc = client.post(
            f"/v1/sense-making/supersessions/{chal_bc['transition_id']}/reject",
            json={},
        )
        assert r_rej_bc.status_code == 200, r_rej_bc.text
        assert graph.ro_query(
            "MATCH (b:Event {id:'lb'}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId, b.supersessionBand"
        ).result_set == [[True, "la", BAND_SETTLED]]

        # 3. P2-1: Alias collision must not fabricate a surviving inbound lock.
        graph.query(
            "CREATE (:Event {id:'x', name:'X', eventKind:'decision', status:'live'}), "
            "(:Event {id:'yalias', name:'Y Alias Canonical', eventKind:'decision', status:'live'}), "
            "(:Event {id:'y', eventId:'yalias', name:'Y Dual', eventKind:'decision', status:'live'}), "
            "(:Event {id:'z', name:'Z', eventKind:'decision', status:'live'})"
        )
        approve_and_lock_in_supersession(sdk, "x", new_id="yalias", actor_id="u1")
        approve_and_lock_in_supersession(sdk, "z", new_id="y", actor_id="u1")
        r_rest_z = client.post("/v1/sense-making/supersessions/z/restore", json={})
        assert r_rest_z.status_code == 200, r_rest_z.text
        assert graph.ro_query(
            "MATCH (y:Event {id:'y'}), (ya:Event {id:'yalias'}) "
            "RETURN y.supersessionLockedIn, y.supersessionTargetId, "
            "       ya.supersessionLockedIn, ya.supersessionTargetId"
        ).result_set == [[False, None, True, "x"]]

        # 4. P2-2: Previously stored legacy sup__ challenge remains rejectable.
        graph.query(
            "CREATE (:Event {id:'leg__acy', name:'Legacy Old', eventKind:'decision', status:'live'}), "
            "(:Event {id:'legnew', name:'Legacy New', eventKind:'decision', status:'live'})"
        )
        graph.query(
            "MATCH (o:Event {id:'leg__acy'}) "
            "SET o.supersessionBand = $band, "
            "    o.supersessionCandidateId = 'legnew', "
            "    o.supersessionChallengeId = 'sup__leg__acy__legnew'",
            params={"band": BAND_UNVERIFIED_CHALLENGE},
        )
        r_leg_rej = client.post(
            "/v1/sense-making/supersessions/sup__leg__acy__legnew/reject",
            json={"old_id": "leg__acy", "new_id": "legnew"},
        )
        assert r_leg_rej.status_code == 200, r_leg_rej.text
        assert graph.ro_query(
            "MATCH (o:Event {id:'leg__acy'}) "
            "RETURN o.supersessionBand, o.supersessionCandidateId, o.supersessionChallengeId"
        ).result_set == [[None, None, None]]

        # 5. Chain restore: A -> B approved, B -> C approved, restore B keeps B locked to A.
        graph.query(
            "CREATE (:Event {id:'ch-a', name:'Ch A', eventKind:'decision', status:'live'}), "
            "(:Event {id:'ch-b', name:'Ch B', eventKind:'decision', status:'live'}), "
            "(:Event {id:'ch-c', name:'Ch C', eventKind:'decision', status:'live'}), "
            "(:Event {id:'ch-d', name:'Ch D', eventKind:'decision', status:'live'})"
        )
        approve_and_lock_in_supersession(sdk, "ch-a", new_id="ch-b", actor_id="u1")
        approve_and_lock_in_supersession(sdk, "ch-b", new_id="ch-c", actor_id="u1")
        r_rest_chb = client.post("/v1/sense-making/supersessions/ch-b/restore", json={})
        assert r_rest_chb.status_code == 200, r_rest_chb.text
        assert graph.ro_query(
            "MATCH (b:Event {id:'ch-b'}) "
            "RETURN b.status, b.supersessionLockedIn, b.supersessionTargetId, b.supersessionBand"
        ).result_set == [["live", True, "ch-a", BAND_SETTLED]]
        s_bd, _ = evaluate_and_record_supersession(
            sdk, "ch-b", "ch-d", label="Event",
            extra_sources=[{"id": "ch-bd-weak", "sourceKind": "agentSession"}],
        )
        assert s_bd is False

        # 6. Auto-settlement via corroborate_supersession must not clear an existing approved lock.
        graph.query(
            "CREATE (:Event {id:'au-a', name:'Au A', eventKind:'decision', status:'live'}), "
            "(:Event {id:'au-b', name:'Au B', eventKind:'decision', status:'live'}), "
            "(:Event {id:'au-d', name:'Au D', eventKind:'decision', status:'live'})"
        )
        approve_and_lock_in_supersession(sdk, "au-a", new_id="au-b", actor_id="u1")
        auto_res = corroborate_supersession(
            sdk,
            "au-d",
            "au-b",
            sources=[
                {"id": f"au-src-{i}", "url": f"https://ex.test/au-{i}", "credibilityTier": "T1", "sourceKind": "document"}
                for i in range(1, 5)
            ],
            verifications=3,
        )
        assert auto_res["superseded"] is True
        assert graph.ro_query(
            "MATCH (b:Event {id:'au-b'}) "
            "RETURN b.supersessionLockedIn, b.supersessionTargetId"
        ).result_set == [[True, "au-a"]]
    finally:
        orig_close()
