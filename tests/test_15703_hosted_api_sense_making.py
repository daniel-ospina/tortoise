"""Task 3 tests (#15703): hosted sense-making router, auth seam, async offload, & write lifecycle."""
from __future__ import annotations

import contextlib
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise.hosted_api import (
    TortoiseSDK,
    app,
    get_current_org_session_ungated,
)


def _base_org(
    *,
    org_id: str = "team-sm-001",
    graph_id: str | None = None,
    graph_namespace: str | None = None,
    membership_role: str | None = "owner",
    scopes: list[str] | None = None,
    legacy_full_access: bool = True,
) -> dict:
    d: dict = {
        "org_id": org_id,
        "key_id": "test-sm-key",
        "tier": "pro",
        "graph_id": graph_id,
        "graph_namespace": graph_namespace or org_id,
        "scopes": list(scopes or []),
        "legacy_full_access": legacy_full_access,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000001",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }
    if membership_role is not None:
        d["membership_role"] = membership_role
    return d


@pytest.fixture
def sense_making_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sm.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    org_state = {"org": _base_org()}

    async def _override_org():
        return dict(org_state["org"])

    # Bypass quota external checks in unit tests while keeping offload & kind gate real
    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk(ns: str = "team-sm-001") -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace=ns)

    try:
        yield client, org_state, _seed_sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_role_scope_graph_lock_visibility_and_feeds(sense_making_client, monkeypatch):
    client, org_state, seed_sdk = sense_making_client
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Cut p99 errors", objectKind="core:goal")["node"]["id"]
        secret_init = sdk.create_entity("object", "Secret initiative", objectKind="core:Project")["node"]["id"]
        public_init = sdk.create_entity("object", "Public initiative", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("addresses", secret_init, goal, direction="->")
        sdk.link_entities("addresses", public_init, goal, direction="->")
        op_src = sdk.create_entity("point", "Operator source", status="live")["node"]["id"]
        op_dst = sdk.create_entity("point", "Operator denied endpoint", status="live")["node"]["id"]
        op_id = sdk._create_operator("IMPL", op_src, [op_dst], direction="->")["id"]
    finally:
        sdk.close()

    # 1. Viewer role: GET works with capabilities.can_write=False; ALL writes 403 INSUFFICIENT_ROLE
    org_state["org"] = _base_org(membership_role="viewer")
    r_goal = client.get(f"/v1/sense-making/goals/{goal}")
    assert r_goal.status_code == 200, r_goal.text
    assert r_goal.json()["capabilities"]["can_write"] is False

    r_write = client.patch(f"/v1/sense-making/entities/{goal}", json={"name": "Nope"})
    assert r_write.status_code == 403
    assert "INSUFFICIENT_ROLE" in r_write.text

    # 2. graphs:read-only API key: GET works, writes 403
    org_state["org"] = _base_org(membership_role=None, scopes=["graphs:read"], legacy_full_access=False)
    assert client.get("/v1/sense-making/goals").status_code == 200
    assert client.get(f"/v1/sense-making/goals/{goal}").json()["capabilities"]["can_write"] is False
    assert client.post(
        f"/v1/sense-making/entities/{public_init}/retract", json={}
    ).status_code == 403

    # 3. Graph-bound tk_ key refuses mismatched ?graph_id= with 403 GRAPH_SCOPE_LOCKED
    org_state["org"] = _base_org(graph_id="gr_bound_a", graph_namespace="org_team-sm-001_gr_bound_a")
    locked = client.get(f"/v1/sense-making/goals/{goal}?graph_id=gr_other")
    assert locked.status_code == 403
    assert "GRAPH_SCOPE_LOCKED" in locked.text

    # 4. Session/org-wide custom ?graph_id= resolves async _resolve_graph_data_namespace, default stays default
    async def _fake_resolve(oid: str, gid: str):
        if oid == "team-sm-001" and gid == "gr_custom":
            return "team-sm-001_custom"
        return None

    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _fake_resolve)
    org_state["org"] = _base_org(graph_id=None, membership_role="owner")
    assert client.get(f"/v1/sense-making/goals/{goal}?graph_id=default").status_code == 200
    assert client.get(f"/v1/sense-making/goals/{goal}?graph_id=missing_gr").status_code == 404

    # 5. Visibility policy omits denied child and fails closed as 404 on denied root / candidates
    import tortoise.sense_making_routes as smr

    class _DenyOne:
        def allows_node(self, eid: str) -> bool:
            return eid not in {secret_init, op_dst}

    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _DenyOne())
    filtered = client.get(f"/v1/sense-making/goals/{goal}").json()
    node_ids = {n["id"] for n in filtered["nodes"]}
    assert public_init in node_ids
    assert secret_init not in node_ids
    assert client.get(f"/v1/sense-making/goals/{secret_init}").status_code == 404
    cand_denied = client.post(
        "/v1/relations/candidates",
        json={"from_id": secret_init, "to_id": goal},
    )
    assert cand_denied.status_code == 404
    # Write routes fail closed on the same visibility seam
    assert client.patch(f"/v1/sense-making/entities/{secret_init}", json={"name": "Nope"}).status_code == 404
    assert client.post(
        "/v1/relations/link",
        json={"from_id": secret_init, "to_id": goal, "predicate": "addresses"},
    ).status_code == 404
    assert client.request("DELETE", f"/v1/operators/{op_id}").status_code == 404
    assert client.post(
        f"/v1/operators/{op_id}/adjust",
        json={"reason": "denied endpoint", "charge": "decrease", "magnitude": "moderate"},
    ).status_code == 404

    # allowed_ids restriction applies to writes as well as reads
    class _AllowedOnly:
        allowed_ids = frozenset({public_init})

        def allows_node(self, eid: str) -> bool:
            return True

    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _AllowedOnly())
    assert client.patch(f"/v1/sense-making/entities/{goal}", json={"name": "Denied"}).status_code == 404
    assert client.patch(f"/v1/sense-making/entities/{public_init}", json={"name": "Allowed"}).status_code == 200

    # 6. Indicator feeds works gracefully when Supabase disabled and merges connected when enabled
    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: None)
    feeds_selfhost = client.get("/v1/sense-making/indicators/feeds")
    assert feeds_selfhost.status_code == 200
    fbody = feeds_selfhost.json()
    assert fbody["connected"] == []
    assert any(item["key"] == "github" for item in fbody["catalog"])


def test_full_write_lifecycle_targets_edit_promote_retract_mitigate_and_decide(sense_making_client, monkeypatch):
    usage = []

    async def observe(org_id, capability):
        usage.append(capability)

    monkeypatch.setattr(ha, "_observe_workspace_use", observe)
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Cut outages", objectKind="core:goal")["node"]["id"]
        draft_init = sdk.create_entity("object", "Draft rollout", objectKind="core:Project", status="draft")["node"]["id"]
        ind_id = sdk.create_entity("object", "Outage count", objectKind="dev:doraMetric")["node"]["id"]
        sdk.create_entity(
            "event", "Reading 0 outages", eventKind="measurement",
            aboutObject=ind_id, value=0.0, unit="count", startedAt="2026-12-15T10:00:00Z",
        )
        # Decision + two options + direct legacy edge
        dec_id = sdk.create_entity("event", "Choose region mode", eventKind="decision")["node"]["id"]
        opt_a = sdk.create_entity("object", "Multi-region", objectKind="core:Project")["node"]["id"]
        opt_b = sdk.create_entity("object", "Single-region", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_a, dec_id)
        sdk.link_entities("consideredIn", opt_b, dec_id)
        claim = sdk.create_entity("point", "Multi-region eliminates single-region outage", status="live")["node"]["id"]
        sdk._set_point_baseline(claim, 9.0, 1.0, source="set-by-author")
        sdk.link_entities("IMPL", claim, opt_a, operator=False, direction="->")
        sdk._check_confidence(recompute=True)
    finally:
        sdk.close()

    # 1. Search & relations/candidates?suggest=true closes SDK before running suggest_relation
    search_resp = client.get("/v1/sense-making/search?q=Multi-region")
    assert search_resp.status_code == 200
    assert any(it["id"] == opt_a for it in search_resp.json()["items"])

    sdk_closed_during_suggest = {"closed": False}
    orig_suggest = __import__("tortoise.relation_candidates", fromlist=["suggest_relation"]).suggest_relation

    import tortoise.sense_making_routes as smr

    suggest_calls = {"n": 0}

    def _spy_suggest(*a, **kw):
        suggest_calls["n"] += 1
        # Suggestion must run only AFTER the SDK was closed
        assert sdk_closed_during_suggest["closed"] is True
        # Verify suggest_relation executes synchronously in worker thread
        return orig_suggest(*a, transport=lambda _p: {"model": "jev", "answers": {"rel_rel0": {"type": "choice", "choice": "addresses"}}}, **kw)

    monkeypatch.setattr(smr, "suggest_relation", _spy_suggest)
    orig_close = TortoiseSDK.close

    def _spy_close(self):
        sdk_closed_during_suggest["closed"] = True
        return orig_close(self)

    monkeypatch.setattr(TortoiseSDK, "close", _spy_close)
    cand_resp = client.post(
        "/v1/relations/candidates?suggest=true",
        json={"from_id": draft_init, "to_id": goal},
    )
    assert cand_resp.status_code == 200, cand_resp.text
    assert sdk_closed_during_suggest["closed"] is True
    assert suggest_calls["n"] == 1

    # 2. Link draft_init -> goal, promote draft -> live, inline PATCH rename
    bad_draft = client.post(
        "/v1/relations/link",
        json={"draft_source": {"layer": "bogus", "title": "Nope"}, "to_id": goal, "predicate": "addresses"},
    )
    assert bad_draft.status_code == 422, bad_draft.text
    bad_param = client.post(
        "/v1/relations/link",
        json={"from_id": draft_init, "to_id": goal, "predicate": "hasPart", "weight": 0.5},
    )
    assert bad_param.status_code == 422, bad_param.text
    # A structural predicate's direction is fixed by the declaration (`hasPart` is
    # `<->`); an explicit conflicting direction is refused, never dropped.
    bad_struct_dir = client.post(
        "/v1/relations/link",
        json={"from_id": draft_init, "to_id": goal, "predicate": "hasPart", "direction": "->"},
    )
    assert bad_struct_dir.status_code == 422, bad_struct_dir.text
    assert usage == []
    lnk = client.post(
        "/v1/relations/link",
        json={"from_id": draft_init, "to_id": goal, "predicate": "addresses", "direction": "->"},
    )
    assert lnk.status_code == 200, lnk.text

    prom = client.post(f"/v1/sense-making/entities/{draft_init}/promote", json={})
    assert prom.status_code == 200, prom.text
    assert prom.json()["status"] == "live"
    assert usage[-1] == "business_map"

    patch_r = client.patch(f"/v1/sense-making/entities/{draft_init}", json={"name": "Zero-downtime rollout"})
    assert patch_r.status_code == 200, patch_r.text
    assert "Zero-downtime rollout" in patch_r.json()["entity"]["title"]

    # 3. Create target on goal referencing existing ind_id -> runs derived_invalidation + judge_and_record
    tgt_r = client.post(
        f"/v1/sense-making/goals/{goal}/targets",
        json={
            "indicator_id": ind_id,
            "target_name": "Max 1 outage",
            "comparator": "<=",
            "threshold": 1.0,
            "dwell": 1,
            "source_type": "github",
            "feed_slug": "deployments",
        },
    )
    assert tgt_r.status_code == 200, tgt_r.text
    tgt_body = tgt_r.json()
    assert tgt_body["goal"]["measurement_status"] == "met"

    # Default target names stay unique when two targets share comparator/threshold
    for _ in range(2):
        default_tgt = client.post(
            f"/v1/sense-making/goals/{goal}/targets",
            json={"indicator_id": ind_id, "comparator": "<=", "threshold": 1.0, "dwell": 1},
        )
        assert default_tgt.status_code == 200, default_tgt.text
    # Default indicator names are unique too when no indicator is supplied
    for _ in range(2):
        default_both = client.post(
            f"/v1/sense-making/goals/{goal}/targets",
            json={"comparator": "<=", "threshold": 2.0, "dwell": 1},
        )
        assert default_both.status_code == 200, default_both.text

    # Lowercase mechanism token normalizes to NAND instead of silently becoming IMPL
    lower_nand = client.post(
        "/v1/relations/link",
        json={"from_id": claim, "to_id": opt_b, "predicate": "nand", "operator": True, "direction": "->"},
    )
    assert lower_nand.status_code == 200, lower_nand.text
    assert lower_nand.json()["predicate"] == "NAND"

    # Invalid comparator -> 422 (never 500)
    bad_tgt = client.post(
        f"/v1/sense-making/goals/{goal}/targets",
        json={"indicator_id": ind_id, "comparator": "not_a_cmp", "threshold": 1.0, "dwell": 1},
    )
    assert bad_tgt.status_code == 422

    # Updating target threshold to impossible bar (<=-1 or < 0) recalculates judgement
    tgt_id = tgt_body["target_id"]
    assert (
        client.patch(f"/v1/sense-making/entities/{tgt_id}", json={"comparator": "not_a_cmp"}).status_code == 422
    )
    upd_tgt = client.patch(
        f"/v1/sense-making/entities/{tgt_id}",
        json={"comparator": "<", "threshold": 0.0, "goal_id": goal, "indicator_id": ind_id},
    )
    assert upd_tgt.status_code == 200, upd_tgt.text
    goal_after = client.get(f"/v1/sense-making/goals/{goal}")
    assert goal_after.status_code == 200
    gv = goal_after.json()
    assert gv["measurement_status"] == "unmet"
    tgt_view = gv["indicators"][0]["targets"][0]
    assert tgt_view["comparator"] == "<" and tgt_view["threshold"] == 0.0

    # 4. Lazy mitigation promotion on direct edge: creates operator, neutralizes direct edge (direction='-'), adjusts
    mit_r = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": claim,
            "target_id": opt_a,
            "mechanism": "IMPL",
            "reason": "Regional DNS TTL adds 45s delay",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert mit_r.status_code == 200, mit_r.text
    assert mit_r.json()["operator_created"] is True
    op_id = mit_r.json()["operator_id"]
    assert op_id

    # Re-mitigating existing operator reports operator_created=False and preserves direction
    mit_r2 = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": claim,
            "target_id": opt_a,
            "mechanism": "IMPL",
            "reason": "Updated drill limitation",
            "charge": "decrease",
            "magnitude": "strong",
        },
    )
    assert mit_r2.status_code == 200
    assert mit_r2.json()["operator_created"] is False

    # Mitigate on pair WITHOUT direct edge mints NO phantom direction='-' edge and rejects bad input before writes
    no_direct_claim = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "point", "kind": "statement", "title": "Clean refutation"},
            "to_id": opt_b,
            "predicate": "refutes",
            "direction": "->",
        },
    )
    assert no_direct_claim.status_code == 200, no_direct_claim.text
    nd_claim_id = no_direct_claim.json()["from_id"]
    client.post(f"/v1/sense-making/entities/{nd_claim_id}/promote", json={})

    assert (
        client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": nd_claim_id,
                "target_id": opt_b,
                "mechanism": "NAND",
                "reason": "  ",
                "charge": "decrease",
                "magnitude": "slight",
            },
        ).status_code
        == 422
    )
    mit_clean = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": nd_claim_id,
            "target_id": opt_b,
            "mechanism": "NAND",
            "reason": "Partial caveat",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert mit_clean.status_code == 200, mit_clean.text

    # Verify direct IMPL edge was neutralized in FalkorDB (`direction == '-'`), and NO phantom direct NAND edge was conjured
    sdk_chk = seed_sdk()
    try:
        dir_rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (c {id:$cid})-[r:IMPL]->(o {id:$oid}) RETURN r.direction",
            params={"cid": claim, "oid": opt_a},
        ).result_set
        assert dir_rows and dir_rows[0][0] == "-"
        phantom_rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (c {id:$cid})-[r:NAND]->(o {id:$oid}) WHERE coalesce(c.is_operator, false) = false RETURN count(r)",
            params={"cid": nd_claim_id, "oid": opt_b},
        ).result_set
        assert phantom_rows[0][0] == 0
    finally:
        sdk_chk.close()

    # Invalid mitigation combo (increase x decisive) -> 422
    bad_mit = client.post(
        f"/v1/operators/{op_id}/adjust",
        json={"reason": "bad", "charge": "increase", "magnitude": "decisive"},
    )
    assert bad_mit.status_code == 422
    # Invalid charge is a 422, not an uncaught ValueError/500
    bad_charge = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": claim,
            "target_id": opt_a,
            "mechanism": "IMPL",
            "reason": "Bad charge",
            "charge": "bogus",
            "magnitude": "slight",
        },
    )
    assert bad_charge.status_code == 422, bad_charge.text
    both_spellings = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": claim,
            "target_id": opt_a,
            "mechanism": "IMPL",
            "reason": "Both spellings",
            "charge": "decrease",
            "magnitude": "slight",
            "strength": 0.3,
        },
    )
    assert both_spellings.status_code == 422, both_spellings.text
    # Blocked Point promotion is 422, never a 200 success
    from operator import methodcaller

    sdk_chk2 = seed_sdk()
    try:
        methodcaller(
            "query",
            "CREATE (p:Point {id:'pt_archived_block', content:'Archived claim', "
            "pointKind:'statement', status:'archived', is_operator:false})",
        )(sdk_chk2._get_proj().g)
    finally:
        sdk_chk2.close()
    blocked_prom = client.post("/v1/sense-making/entities/pt_archived_block/promote", json={})
    assert blocked_prom.status_code == 422, blocked_prom.text
    assert "PROMOTE_BLOCKED" in blocked_prom.text

    # Valid annotator adjust on operator succeeds
    ann_r = client.post(
        f"/v1/operators/{op_id}/adjust",
        json={"bias": 0.0, "precision": 0.8},
    )
    assert ann_r.status_code == 200, ann_r.text
    sdk_chk_ann = seed_sdk()
    try:
        ann_rows = sdk_chk_ann._get_proj().g.ro_query(
            "MATCH (op:Point {id:$id}) RETURN op.annotator_bias, op.annotator_precision",
            params={"id": op_id},
        ).result_set
        assert ann_rows and ann_rows[0][0] == 0.0 and ann_rows[0][1] == 0.8
    finally:
        sdk_chk_ann.close()

    # 5. Decision select & promote-option -> addresses goal + preserves selectedIn
    sel_r = client.post(f"/v1/decisions/{dec_id}/select", json={"option_id": opt_a})
    assert sel_r.status_code == 200, sel_r.text
    prom_opt = client.post(
        f"/v1/decisions/{dec_id}/promote-option",
        json={"option_id": opt_a, "goal_id": goal},
    )
    assert prom_opt.status_code == 200, prom_opt.text
    assert prom_opt.json()["initiative_id"] == opt_a
    assert f"#/map/goals/{goal}" in (prom_opt.json().get("workspace_url") or "")

    # 6. DELETE operator + atomic #13035 retract on Goal Object + structural pack verb `realises`
    feat_r = seed_sdk()
    try:
        feat_id = feat_r.create_entity("object", "Audit log", objectKind="product-strategy:feature")["node"]["id"]
        cap_id = feat_r.create_entity("object", "SOC2 Readiness", objectKind="product-strategy:capability")["node"]["id"]
        sub_goal_id = feat_r.create_entity("object", "Reduce audit prep", objectKind="core:WorkItem", goalState="active")["node"]["id"]
    finally:
        feat_r.close()
    assert (
        client.post("/v1/relations/link", json={"from_id": feat_id, "to_id": cap_id, "predicate": "realises"}).status_code
        == 200
    )
    assert client.post(
        "/v1/relations/link",
        json={"from_id": feat_id, "to_id": cap_id, "predicate": "realises", "operator": True},
    ).status_code == 422
    sdk_struct = seed_sdk()
    try:
        src_obj = sdk_struct.create_entity("object", "Reference source", objectKind="core:WorkItem")["node"]["id"]
        dst_obj = sdk_struct.create_entity("object", "Reference target", objectKind="core:WorkItem")["node"]["id"]
        # packs/marketing/manifest.yaml declares the endpoint kinds for authoredBy.
        article = sdk_struct.create_entity(
            "object", "Launch announcement", objectKind="marketing:competitorContent"
        )["node"]["id"]
        author = sdk_struct.create_entity(
            "object", "Example publisher", objectKind="product-strategy:competitor"
        )["node"]["id"]
        src_pt = sdk_struct.create_entity("point", "Derived source", status="live")["node"]["id"]
        dst_pt = sdk_struct.create_entity("point", "Derived target", status="live")["node"]["id"]
    finally:
        sdk_struct.close()
    for pred, from_id, to_id in (
        ("references", src_obj, dst_obj),
        ("authoredBy", article, author),
        ("wasDerivedFrom", src_pt, dst_pt),
    ):
        link_r = client.post(
            "/v1/relations/link",
            json={"from_id": from_id, "to_id": to_id, "predicate": pred},
        )
        assert link_r.status_code == 200, (pred, link_r.text)
    sdk_ref_chk = seed_sdk()
    try:
        phantom = sdk_ref_chk._get_proj().g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN count(*)",
            params={"u": src_obj},
        ).result_set
        assert phantom[0][0] == 0
    finally:
        sdk_ref_chk.close()
    ret_subgoal = client.post(f"/v1/sense-making/entities/{sub_goal_id}/retract", json={})
    assert ret_subgoal.status_code == 200, ret_subgoal.text
    assert ret_subgoal.json()["status"] == "archived"
    assert ret_subgoal.json()["goal_state"] == "abandoned"

    del_op = client.request("DELETE", f"/v1/operators/{op_id}")
    assert del_op.status_code == 200, del_op.text
    sdk_chk_del = seed_sdk()
    try:
        assert not (sdk_chk_del.get_entity(op_id) or {}).get("id")
    finally:
        sdk_chk_del.close()

    ret_goal = client.post(f"/v1/sense-making/entities/{goal}/retract", json={})
    assert ret_goal.status_code == 200, ret_goal.text
    assert ret_goal.json()["status"] == "archived"
    assert ret_goal.json()["goal_state"] == "abandoned"

    # History & decisions endpoints remain readable
    assert client.get(f"/v1/sense-making/entities/{claim}/history").status_code == 200
    assert client.get("/v1/sense-making/decisions").status_code == 200
    assert client.get(f"/v1/sense-making/decisions/{dec_id}").status_code == 200


@pytest.mark.anyio
async def test_session_user_org_stamps_membership_role_in_place(monkeypatch):
    from starlette.requests import Request

    from tortoise import supabase_control

    class _FakeCP:
        pass

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(supabase_control, "get_control_plane", lambda: _FakeCP())
    monkeypatch.setattr(
        supabase_control,
        "user_memberships",
        lambda _cp, _uid: [
            {"org_id": "org-a", "role": "owner"},
            {"org_id": "org-b", "role": "viewer"},
        ],
    )
    monkeypatch.setattr(
        supabase_control,
        "_orgs_row_fail_soft",
        lambda _cp, oid, **_kw: {"org_id": oid, "tier": "pro"},
    )
    monkeypatch.setattr(
        supabase_control,
        "default_graph_for_credential",
        lambda *_a, **_kw: ("org_b_ns", "gr_default_b", True),
    )

    async def _noop_async(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_abuse_post_auth", _noop_async)
    monkeypatch.setattr(ha, "_org_node_sync_limits", lambda _oid: {"max_api_keys": 5})

    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/v1/sense-making/goals",
            "query_string": b"org_id=org-b",
            "headers": [],
        }
    )
    resolved = await ha._session_user_org(req, {"user_id": "9f2c1a40-0000-4a00-8000-000000000001"})
    assert resolved["org_id"] == "org-b"
    assert resolved["membership_role"] == "viewer"
    _scoped, caps, _vis = await __import__(
        "tortoise.sense_making_routes", fromlist=["_authorize_workspace_access"]
    )._authorize_workspace_access(resolved, "read", "sense_making.goals")
    assert caps["can_write"] is False

    # P0: Session-JWT owner (key_id absent, legacy_full_access absent, scopes absent) CAN write
    req_owner = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/sense-making/entities/e1/promote",
            "query_string": b"org_id=org-a",
            "headers": [],
        }
    )
    owner_org = await ha._session_user_org(req_owner, {"user_id": "9f2c1a40-0000-4a00-8000-000000000001"})
    assert "key_id" not in owner_org and "legacy_full_access" not in owner_org and "scopes" not in owner_org
    assert owner_org["membership_role"] == "owner"
    authz = __import__("tortoise.sense_making_routes", fromlist=["_authorize_workspace_access"])._authorize_workspace_access
    _so, owner_read_caps, _v = await authz(owner_org, "read", "sense_making.goals")
    assert owner_read_caps["can_write"] is True
    _sw, owner_write_caps, _vw = await authz(owner_org, "write", "sense_making.entity_promote")
    assert owner_write_caps["can_write"] is True


def test_mitigate_rejects_invalid_credibility_before_mutating_direct_edge(sense_making_client):
    client, _org_state, _seed_sdk = sense_making_client

    sdk = _seed_sdk("team-sm-001")
    try:
        dec_id = sdk.create_entity("event", "Pick failover mechanism", eventKind="decision")["node"]["id"]
        opt_id = sdk.create_entity("object", "Active-active DNS", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_id, dec_id)
        claim_id = sdk.create_entity("point", "DNS TTL converges in 30s", pointKind="statement")["node"]["id"]
        sdk._set_point_baseline(claim_id, 8.0, 2.0, source="set-by-author")
        sdk.link_entities("IMPL", claim_id, opt_id, direction="->")
    finally:
        sdk.close()

    before = client.get(f"/v1/sense-making/decisions/{dec_id}")
    assert before.status_code == 200, before.text
    impl_before = [e for e in before.json()["edges"] if e["from_id"] == claim_id and e["to_id"] == opt_id]
    assert len(impl_before) == 1
    assert impl_before[0].get("operator_id") is None

    bad = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": claim_id,
            "target_id": opt_id,
            "mechanism": "IMPL",
            "reason": "Bogus credibility should fail before neutralizing direct edge",
            "charge": "decrease",
            "magnitude": "moderate",
            "credibility": "totally-invalid-tier",
        },
    )
    assert bad.status_code == 422, bad.text

    after = client.get(f"/v1/sense-making/decisions/{dec_id}")
    assert after.status_code == 200, after.text
    impl_after = [e for e in after.json()["edges"] if e["from_id"] == claim_id and e["to_id"] == opt_id]
    assert len(impl_after) == 1
    assert impl_after[0].get("operator_id") is None


def test_mitigating_an_addresses_link_keeps_its_predicate_in_the_cascade(sense_making_client):
    """Promoting a direct `addresses` edge to an operator must keep its label."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Mitigated goal", objectKind="core:goal")["node"]["id"]
        init = sdk.create_entity("object", "Mitigated initiative", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("addresses", init, goal, direction="->")
    finally:
        sdk.close()

    mit = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": init,
            "target_id": goal,
            "mechanism": "IMPL",
            "reason": "Only partially funded",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert mit.status_code == 200, mit.text
    cascade = client.get(f"/v1/sense-making/goals/{goal}")
    assert cascade.status_code == 200, cascade.text
    assert init in {n["id"] for n in cascade.json()["nodes"]}


def test_create_standalone_goal_and_terminal_retract(sense_making_client):
    client, org_state, _ = sense_making_client

    org_state["org"]["membership_role"] = "viewer"
    denied = client.post("/v1/sense-making/goals", json={"title": "Blocked goal"})
    assert denied.status_code == 403, denied.text

    org_state["org"]["membership_role"] = "owner"
    created = client.post("/v1/sense-making/goals", json={"title": "Cut p99 latency below 150ms"})
    assert created.status_code == 200, created.text
    payload = created.json()
    gid = payload["goal_id"]
    assert payload["id"] == gid
    assert payload["status"] == "live"
    assert payload["goal_state"] == "active"
    assert "#/map/goals/" in payload["workspace_url"]

    goals = client.get("/v1/sense-making/goals")
    assert goals.status_code == 200
    assert any(g["id"] == gid and g["title"] == "Cut p99 latency below 150ms" for g in goals.json()["goals"])

    # Retracting a Goal is terminal under ONTOLOGY §4.3 — attempting promote returns 422
    ret_goal = client.post(f"/v1/sense-making/entities/{gid}/retract", json={"reason": "test"})
    assert ret_goal.status_code == 200
    assert ret_goal.json()["goal_state"] == "abandoned"
    promote_terminal = client.post(f"/v1/sense-making/entities/{gid}/promote", json={})
    assert promote_terminal.status_code == 422


def test_draft_source_and_diary_layers_create_through_link_endpoint(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Draft target goal", objectKind="core:goal")["node"]["id"]
    finally:
        sdk.close()

    src = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "source", "kind": "postmortem", "title": "Draft postmortem"},
            "to_id": goal,
            "predicate": "related",
        },
    )
    assert src.status_code == 200, src.text
    diary = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "diary", "title": "Draft entry", "authoredBy": "agent"},
            "to_id": goal,
            "predicate": "related",
        },
    )
    assert diary.status_code == 200, diary.text
    missing_author = client.post(
        "/v1/relations/link",
        json={"draft_source": {"layer": "diary", "title": "No author"}, "to_id": goal, "predicate": "related"},
    )
    assert missing_author.status_code == 422, missing_author.text

    sdk_chk = seed_sdk()
    try:
        src_rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (n) WHERE n.id = $id RETURN labels(n), properties(n)",
            params={"id": src.json()["from_id"]},
        ).result_set
        assert src_rows and "Source" in src_rows[0][0]
        assert src_rows[0][1].get("documentKind") == "postmortem"
        diary_rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (n) WHERE n.id = $id RETURN labels(n), properties(n)",
            params={"id": diary.json()["from_id"]},
        ).result_set
        assert diary_rows and "Point" in diary_rows[0][0]
        assert diary_rows[0][1].get("pointKind") == "diary" and diary_rows[0][1].get("status") == "draft"
    finally:
        sdk_chk.close()


def test_operator_mediated_relations_refuse_explicit_operator_false(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Op false goal", objectKind="core:goal")["node"]["id"]
        opt = sdk.create_entity("object", "Op false option", objectKind="core:Project")["node"]["id"]
        claim = sdk.create_entity("point", "Op false claim", status="live")["node"]["id"]
    finally:
        sdk.close()

    for predicate, (src, dst) in (
        ("supports", (claim, opt)),
        ("refutes", (claim, opt)),
        ("mutuallySupportive", (goal, opt)),
        ("mutuallyExclusive", (goal, opt)),
        ("coherence", (goal, opt)),
    ):
        resp = client.post(
            "/v1/relations/link",
            json={"from_id": src, "to_id": dst, "predicate": predicate, "operator": False},
        )
        assert resp.status_code == 422, (predicate, resp.text)


def test_retracting_non_goal_object_retires_derived_judgements(sense_making_client):
    """Archiving an indicator/target retires the live judgements it was part of.

    `goal_judgement.live_judgements` ANDs every supplied dimension, so one id
    supplied to all three fields matches no judgement; the sweep must be scoped
    per dimension or the retraction silently invalidates nothing.
    """
    from tortoise import goal_judgement

    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Retract goal", objectKind="core:goal")["node"]["id"]
        ind_id = sdk.create_entity("object", "Retract indicator", objectKind="dev:doraMetric")["node"]["id"]
        sdk.create_entity(
            "event", "Reading 0", eventKind="measurement",
            aboutObject=ind_id, value=0.0, unit="count", startedAt="2026-12-15T10:00:00Z",
        )
    finally:
        sdk.close()

    created = client.post(
        f"/v1/sense-making/goals/{goal}/targets",
        json={"indicator_id": ind_id, "comparator": "<=", "threshold": 1.0, "dwell": 1},
    )
    assert created.status_code == 200, created.text

    sdk = seed_sdk()
    try:
        assert goal_judgement.live_judgements(sdk, indicator_id=ind_id), "judgement should exist before retract"
    finally:
        sdk.close()

    retracted = client.post(f"/v1/sense-making/entities/{ind_id}/retract", json={})
    assert retracted.status_code == 200, retracted.text

    sdk = seed_sdk()
    try:
        assert goal_judgement.live_judgements(sdk, indicator_id=ind_id) == []
    finally:
        sdk.close()


def test_promote_option_rolls_back_option_fields_on_failure(sense_making_client, monkeypatch):
    """A failed promote must not leave an existing option renamed / marked live."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        dec = sdk.create_entity("event", "Failed promote decision", eventKind="decision")["node"]["id"]
        opt = sdk.create_entity("object", "Original option name", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt, dec)
    finally:
        sdk.close()

    import tortoise.sense_making_routes as smr

    monkeypatch.setattr(smr.decide_wiring, "SELECTION_PREDICATE", "not_a_declared_relation")
    resp = client.post(
        f"/v1/decisions/{dec}/promote-option",
        json={"option_id": opt, "title": "Renamed by failed promote"},
    )
    assert resp.status_code in (422, 500), resp.text

    sdk_chk = seed_sdk()
    try:
        rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (n) WHERE n.id=$id RETURN properties(n)", params={"id": opt}
        ).result_set
        props = rows[0][0]
        assert props.get("name") == "Original option name"
        assert props.get("status") is None
    finally:
        sdk_chk.close()


def test_relations_link_refuses_decision_edges_on_non_decisions(sense_making_client):
    """The generic link door cannot bypass the decision-lifecycle guard."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        not_a_decision = sdk.create_entity("object", "Not a decision", objectKind="core:goal")["node"]["id"]
        option = sdk.create_entity("object", "Some option", objectKind="core:Project")["node"]["id"]
    finally:
        sdk.close()

    for predicate in ("selectedIn", "consideredIn"):
        resp = client.post(
            "/v1/relations/link",
            json={"from_id": option, "to_id": not_a_decision, "predicate": predicate},
        )
        assert resp.status_code == 422, (predicate, resp.text)



def test_goal_create_refuses_a_folded_name_collision_without_mutating_the_holder(sense_making_client):
    """A name held by a folded spelling must 409 BEFORE any write lands on it."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        holder = sdk.create_entity("object", "The Owner", objectKind="core:Project")["node"]["id"]
    finally:
        sdk.close()

    resp = client.post("/v1/sense-making/goals", json={"title": "the owner"})
    assert resp.status_code == 409, resp.text

    sdk_chk = seed_sdk()
    try:
        rows = sdk_chk._get_proj().g.ro_query(
            "MATCH (n) WHERE n.id=$id RETURN properties(n)", params={"id": holder}
        ).result_set
        props = rows[0][0]
        assert props.get("objectKind") == "core:Project"
        assert not props.get("goalState")
    finally:
        sdk_chk.close()


def test_goal_target_defaults_are_goal_scoped(sense_making_client):
    """Two goals may create a target with the same comparator/threshold."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal_a = sdk.create_entity("object", "First goal", objectKind="core:goal")["node"]["id"]
        goal_b = sdk.create_entity("object", "Second goal", objectKind="core:goal")["node"]["id"]
    finally:
        sdk.close()

    for gid in (goal_a, goal_b):
        resp = client.post(
            f"/v1/sense-making/goals/{gid}/targets",
            json={"comparator": "<=", "threshold": 5.0, "dwell": 1},
        )
        assert resp.status_code == 200, (gid, resp.text)


def test_patch_target_does_not_mutate_a_visibility_denied_judgement(sense_making_client, monkeypatch):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    from tortoise import goal_judgement as gj

    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Denied prior goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Denied prior indicator", objectKind="dev:doraMetric")["node"]["id"]
        tgt = sdk.create_entity(
            "object", "Denied prior target", objectKind="core:target",
            comparator="<=", threshold=1.0, dwell=1,
        )["node"]["id"]
        sdk.link_entities("measuredBy", goal, ind, direction="->")
        sdk.link_entities("hasTarget", ind, tgt, direction="->")
        sdk.create_entity(
            "event", "Denied prior reading", eventKind="measurement",
            aboutObject=ind, value=0.0, unit="count", startedAt="2026-12-15T10:00:00Z",
        )["node"]["id"]
        prior = gj.record_judgement(
            sdk,
            goal_id=goal,
            indicator_id=ind,
            target=gj.Target(target_id=tgt, comparator="<=", threshold=1.0, dwell=1),
            judgement=gj.compare(
                gj.latest_readings(sdk, ind, limit=10),
                gj.Target(target_id=tgt, comparator="<=", threshold=1.0, dwell=1),
                previous_state="unknown",
            ),
        )
        prior_id = prior["point_id"]
        assert prior_id
        before = dict(sdk._get_point(prior_id) or {})
    finally:
        sdk.close()

    import tortoise.sense_making_routes as smr

    class _DenyPrior:
        def allows_node(self, eid: str) -> bool:
            return eid != prior_id

    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _DenyPrior())
    patch = client.patch(
        f"/v1/sense-making/entities/{tgt}",
        json={"comparator": "<", "threshold": 0.0, "goal_id": goal, "indicator_id": ind},
    )
    assert patch.status_code == 200, patch.text

    sdk2 = seed_sdk()
    try:
        after = dict(sdk2._get_point(prior_id) or {})
        assert after.get("status") == before.get("status") == "live"
        assert after.get("judgementState") == before.get("judgementState")
        assert after.get("validUntil") == before.get("validUntil")
        live = gj.live_judgements(sdk2, goal_id=goal, indicator_id=ind, target_id=tgt)
        assert [j["id"] for j in live] == [prior_id]
    finally:
        sdk2.close()


def test_decision_select_close_readings_skip_visibility_denied_options(sense_making_client, monkeypatch):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        dec = sdk.create_entity("event", "Pick an option", eventKind="decision")["node"]["id"]
        opt_a = sdk.create_entity("object", "Visible option", objectKind="core:Project")["node"]["id"]
        opt_b = sdk.create_entity("object", "Denied option", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", opt_a, dec)
        sdk.link_entities("consideredIn", opt_b, dec)
    finally:
        sdk.close()

    import tortoise.sense_making_routes as smr

    class _DenyOption:
        def allows_node(self, eid: str) -> bool:
            return eid != opt_b

    monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _DenyOption())
    resp = client.post(f"/v1/decisions/{dec}/select", json={"option_id": opt_a})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["result"]["close_readings"]["written"] <= 1
    sdk2 = seed_sdk()
    try:
        rows = sdk2._get_proj().g.ro_query(
            "MATCH (e:Event)-[:aboutObject]->(o:Object) "
            "WHERE e.eventKind = 'decisionReading' AND o.id = $oid RETURN count(e)",
            params={"oid": opt_b},
        ).result_set
        assert rows[0][0] == 0
    finally:
        sdk2.close()


def test_goal_target_rolls_back_derived_state_when_projection_fails(sense_making_client, monkeypatch):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Rollback goal", objectKind="core:goal")["node"]["id"]
        ind = sdk.create_entity("object", "Rollback indicator", objectKind="dev:doraMetric")["node"]["id"]
        sdk.create_entity(
            "event", "Rollback reading", eventKind="measurement",
            aboutObject=ind, value=1.0, unit="%", startedAt="2026-12-15T10:00:00Z",
        )
    finally:
        sdk.close()

    import tortoise.sense_making_routes as smr
    from tortoise import goal_judgement as gj

    def _boom(*_a, **_kw):
        raise RuntimeError("projection failed after derived writes")

    monkeypatch.setattr(smr, "goal_cascade_projection", _boom)
    resp = client.post(
        f"/v1/sense-making/goals/{goal}/targets",
        json={"indicator_id": ind, "comparator": "<=", "threshold": 2.0, "dwell": 1},
    )
    assert resp.status_code == 500
    sdk2 = seed_sdk()
    try:
        assert gj.live_judgements(sdk2, goal_id=goal, indicator_id=ind) == []
        assert not (sdk2.get_entity(goal) or {}).get("goalState")
        edge_rows = sdk2._get_proj().g.ro_query(
            "MATCH (g)-[r]->(i) WHERE g.id = $gid AND i.id = $iid "
            "AND (type(r) = 'measuredBy' OR (type(r) = 'IMPL' AND r.label = 'measuredBy')) "
            "RETURN count(r)",
            params={"gid": goal, "iid": ind},
        ).result_set
        assert edge_rows[0][0] == 0
    finally:
        sdk2.close()


def test_draft_source_preserves_url_and_draft_status(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Draft source goal", objectKind="core:goal")["node"]["id"]
    finally:
        sdk.close()
    url = "https://example.test/postmortem-a"
    first = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "source", "title": "Postmortem A", "url": url},
            "to_id": goal,
            "predicate": "references",
        },
    )
    assert first.status_code == 200, first.text
    src_id = first.json()["from_id"]
    sdk2 = seed_sdk()
    try:
        src = sdk2.get_entity(src_id)
        assert src.get("url") == url
        assert src.get("status") == "draft"
        rows = sdk2._get_proj().g.ro_query(
            "MATCH (s:Source {id:$sid})-[:references]->(g) WHERE g.id = $gid RETURN count(*)",
            params={"sid": src_id, "gid": goal},
        ).result_set
        assert rows[0][0] >= 1
    finally:
        sdk2.close()
    duplicate = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "source", "title": "Different title", "url": url},
            "to_id": goal,
            "predicate": "references",
        },
    )
    assert duplicate.status_code == 409, duplicate.text


def test_relation_link_refuses_negative_or_flipped_declared_direction(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Direction goal", objectKind="core:goal")["node"]["id"]
        init = sdk.create_entity("object", "Direction initiative", objectKind="core:Project")["node"]["id"]
    finally:
        sdk.close()
    for direction in ("-", "<-"):
        resp = client.post(
            "/v1/relations/link",
            json={
                "from_id": init,
                "to_id": goal,
                "predicate": "addresses",
                "direction": direction,
            },
        )
        assert resp.status_code == 422, (direction, resp.text)


def test_references_to_legacy_event_without_id_writes_edge(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        url = "https://example.test/legacy-event-source"
        src = sdk.register_source(url, "document")
        src_id = src["id"]
        sdk._get_proj().g.query(
            "CREATE (e:Event {eventId:'ev_legacy_1', eventKind:'meeting', name:'Legacy Event'})"
        )
    finally:
        sdk.close()
    resp = client.post(
        "/v1/relations/link",
        json={"from_id": src_id, "to_id": "ev_legacy_1", "predicate": "references"},
    )
    assert resp.status_code == 200, resp.text
    sdk2 = seed_sdk()
    try:
        rows = sdk2._get_proj().g.ro_query(
            "MATCH (s:Source {id:$sid})-[:references]->(e:Event {eventId:'ev_legacy_1'}) "
            "RETURN count(*)",
            params={"sid": src_id},
        ).result_set
        assert rows[0][0] == 1
    finally:
        sdk2.close()


def test_draft_source_existing_url_only_source_conflicts_without_mutation(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Legacy source goal", objectKind="core:goal")["node"]["id"]
        legacy_url = "https://example.test/legacy-source-only"
        sdk._get_proj().g.query(
            "CREATE (s:Source {url:$u, status:'live', title:'Legacy source'})",
            params={"u": legacy_url},
        )
    finally:
        sdk.close()
    resp = client.post(
        "/v1/relations/link",
        json={
            "draft_source": {"layer": "source", "title": "Legacy source", "url": legacy_url},
            "to_id": goal,
            "predicate": "references",
        },
    )
    assert resp.status_code == 409, resp.text
    sdk2 = seed_sdk()
    try:
        rows = sdk2._get_proj().g.ro_query(
            "MATCH (s:Source {url:$u}) RETURN s.id, s.status",
            params={"u": legacy_url},
        ).result_set
        assert len(rows) == 1
        assert rows[0][1] == "live"
    finally:
        sdk2.close()


def test_relations_candidates_suggest_exception_returns_fixed_token(
    sense_making_client, monkeypatch
):
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Leak guard goal", objectKind="core:goal")["node"]["id"]
        init_id = sdk.create_entity("object", "Leak guard initiative", status="draft", objectKind="core:Project")["node"]["id"]
    finally:
        sdk.close()

    import tortoise.sense_making_routes as smr

    def _boom(*_a, **_kw):
        raise RuntimeError("secret internal stack detail")

    monkeypatch.setattr(smr, "suggest_relation", _boom)
    resp = client.post(
        "/v1/relations/candidates?suggest=true",
        json={"from_id": init_id, "to_id": goal},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["suggested_id"] is None
    assert body["degraded_reason"] == "suggestion_unavailable"
    assert "secret internal" not in resp.text


def test_model_blueprint_kind_instances_neighborhood_and_search_groups(sense_making_client):
    client, org_state, seed_sdk = sense_making_client
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Zero-downtime releases", objectKind="core:goal")["node"]["id"]
        svc = sdk.create_entity("object", "Checkout API", objectKind="dev:software")["node"]["id"]
        db = sdk.create_entity("object", "Orders DB", objectKind="dev:database")["node"]["id"]
        team = sdk.create_entity("subject", "Platform Squad", subjectKind="core:Team")["node"]["id"]
        dec = sdk.create_entity("event", "Pick event bus", eventKind="decision")["node"]["id"]
        sdk.link_entities("ownedBy", svc, team)
        sdk.link_entities("dependsOn", svc, db)
        sdk.link_entities("related", svc, goal)
        sdk.link_entities("consideredIn", svc, dec)
    finally:
        sdk.close()

    org_state["org"] = _base_org(membership_role="owner")
    bp = client.get("/v1/sense-making/model/blueprint?include_empty=true")
    assert bp.status_code == 200, bp.text
    bp_json = bp.json()
    assert bp_json["capabilities"]["can_write"] is True
    assert bp_json["total_entities"] == 4
    assert any(k["is_empty"] for k in bp_json["kinds"])

    inst = client.get("/v1/sense-making/model/kinds/dev:software")
    assert inst.status_code == 200, inst.text
    assert [n["id"] for n in inst.json()["instances"]] == [svc]

    nh = client.get(f"/v1/sense-making/entities/{svc}/neighborhood")
    assert nh.status_code == 200, nh.text
    nh_json = nh.json()
    assert nh_json["entity"]["id"] == svc
    assert [o["id"] for o in nh_json["owners"]] == [team]
    assert [g["id"] for g in nh_json["linked_goals"]] == [goal]
    assert [d["decision_id"] for d in nh_json["linked_decisions"]] == [dec]

    nh_filtered = client.get(f"/v1/sense-making/entities/{svc}/neighborhood?neighbor_kinds=dev:database")
    assert nh_filtered.status_code == 200, nh_filtered.text
    assert [n["id"] for n in nh_filtered.json()["nodes"]] == [db]

    missing = client.get("/v1/sense-making/entities/does-not-exist/neighborhood")
    assert missing.status_code == 404

    org_state["org"] = _base_org(membership_role="viewer")
    viewer_bp = client.get("/v1/sense-making/model/blueprint")
    assert viewer_bp.status_code == 200
    assert viewer_bp.json()["capabilities"]["can_write"] is False

    search = client.get("/v1/sense-making/search?q=Checkout")
    assert search.status_code == 200, search.text
    assert any(it["id"] == svc and it["search_group"] == "object" for it in search.json()["items"])


def test_decision_position_axis_ending_refuses_select_and_promote(
    sense_making_client,
):
    """A decision ended only on the position axis is refused on both doors."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        cases = {}
        for key in ("closed", "slot", "live", "draft"):
            props = {"status": "draft"} if key == "draft" else {}
            did = sdk.create_entity(
                "event", f"Decision {key}", eventKind="decision", **props,
            )["node"]["id"]
            opt = sdk.create_entity(
                "object", f"Option {key}", objectKind="core:Project",
            )["node"]["id"]
            sdk.link_entities("consideredIn", opt, did)
            cases[key] = (did, opt)
        sdk._update_entity(cases["closed"][0], isClosed=True)
        sdk._update_entity(cases["slot"][0], pipelineSlot="terminal")
    finally:
        sdk.close()

    for key in ("closed", "slot"):
        did, opt = cases[key]
        sel = client.post(f"/v1/decisions/{did}/select", json={"option_id": opt})
        assert sel.status_code == 422, (key, sel.text)
        prom = client.post(
            f"/v1/decisions/{did}/promote-option",
            json={"option_id": opt},
        )
        assert prom.status_code == 422, (key, prom.text)

    for key in ("live", "draft"):
        did, opt = cases[key]
        sel = client.post(f"/v1/decisions/{did}/select", json={"option_id": opt})
        assert sel.status_code == 200, (key, sel.text)
        prom = client.post(
            f"/v1/decisions/{did}/promote-option",
            json={"option_id": opt},
        )
        assert prom.status_code == 200, (key, prom.text)


def test_relation_link_serves_and_pack_coherence_operators(sense_making_client, monkeypatch):
    """Codex R10-F2: REST /v1/relations/link handles serves and pack coherence verbs."""
    from tortoise import hosted_api as ha

    recorded: list[int] = []
    real_record = ha._record_write_op

    def _spy_record(scoped_org, *, nodes_written=0, **_kw):
        recorded.append(int(nodes_written))
        return real_record(scoped_org, nodes_written=nodes_written, **_kw)

    monkeypatch.setattr(ha, "_record_write_op", _spy_record)

    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")
    sdk = seed_sdk()
    try:
        p1 = sdk.create_entity("object", "Svc P1", objectKind="product-strategy:component")["node"]["id"]
        c1 = sdk.create_entity("object", "Svc C1", objectKind="product-strategy:component")["node"]["id"]
        p2 = sdk.create_entity("object", "Svc P2", objectKind="product-strategy:component")["node"]["id"]
        c2 = sdk.create_entity("object", "Svc C2", objectKind="product-strategy:component")["node"]["id"]
        p3 = sdk.create_entity("object", "Svc P3", objectKind="product-strategy:component")["node"]["id"]
        c3 = sdk.create_entity("object", "Svc C3", objectKind="product-strategy:component")["node"]["id"]
        p4 = sdk.create_entity("object", "Svc P4", objectKind="product-strategy:component")["node"]["id"]
        c4 = sdk.create_entity("object", "Svc C4", objectKind="product-strategy:component")["node"]["id"]
        p5 = sdk.create_entity("object", "Svc P5", objectKind="product-strategy:component")["node"]["id"]
        c5 = sdk.create_entity("object", "Svc C5", objectKind="product-strategy:component")["node"]["id"]
        t1 = sdk.create_entity("object", "Tranche 1", objectKind="venture:tranche")["node"]["id"]
        d1 = sdk.create_entity("object", "Cond 1", objectKind="venture:condition")["node"]["id"]
        t2 = sdk.create_entity("object", "Tranche 2", objectKind="venture:tranche")["node"]["id"]
        d2 = sdk.create_entity("object", "Cond 2", objectKind="venture:condition")["node"]["id"]
    finally:
        sdk.close()

    # serves rejects operator=False, conflicting label, confidence/weight, and non-'->' directions
    for bad in (
        {"from_id": p1, "to_id": c1, "predicate": "serves", "operator": False},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "label": "providesPlatform"},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "confidence": 0.8},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "direction": "<-"},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "direction": "<->"},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "direction": "bidirectional"},
        {"from_id": p1, "to_id": c1, "predicate": "serves", "direction": ""},
        {"from_id": p1, "to_id": c1, "predicate": "coherence", "label": "serves", "direction": "<-"},
        {"from_id": p1, "to_id": c1, "predicate": "coherence", "label": "serves", "direction": "<->"},
        {"from_id": p1, "to_id": c1, "predicate": "coherence", "label": "serves", "direction": "bidirectional"},
        {"from_id": p1, "to_id": c1, "predicate": "coherence", "label": "serves", "direction": ""},
        {"from_id": t1, "to_id": d1, "predicate": "gatedBy", "operator": False},
        {"from_id": t1, "to_id": d1, "predicate": "gatedBy", "confidence": 0.5},
    ):
        resp = client.post("/v1/relations/link", json=bad)
        assert resp.status_code == 422, (bad, resp.text)

    # serves with operator=None and operator=True both return operator_id and count nodes_written
    for src, dst, op_flag in ((p1, c1, None), (p2, c2, True)):
        recorded.clear()
        body = {"from_id": src, "to_id": dst, "predicate": "serves"}
        if op_flag is not None:
            body["operator"] = op_flag
        resp = client.post("/v1/relations/link", json=body)
        assert resp.status_code == 200, (body, resp.text)
        data = resp.json()
        assert data["operator_id"], data
        assert data["result"]["is_operator"] is True, data
        assert data["result"]["label"] == "serves", data
        assert data["result"]["direction"] == "->", data
        assert data["result"]["direction_basis"] == "semantics", data
        assert recorded == [1], recorded

    # Legacy 'unidirectional' alias normalizes to canonical '->' with explicit basis
    for body in (
        {"from_id": p3, "to_id": c3, "predicate": "serves", "direction": "unidirectional"},
        {
            "from_id": p4,
            "to_id": c4,
            "predicate": "coherence",
            "label": "serves",
            "direction": "unidirectional",
        },
        {
            "from_id": p5,
            "to_id": c5,
            "predicate": "coherence",
            "label": "ser-ves",
            "direction": "unidirectional",
        },
    ):
        resp = client.post("/v1/relations/link", json=body)
        assert resp.status_code == 200, (body, resp.text)
        data = resp.json()
        assert data["result"]["is_operator"] is True, data
        assert data["result"]["label"] == "serves", data
        assert data["result"]["direction"] == "->", data
        assert data["result"]["direction_basis"] == "explicit", data

    # Dedicated serves direction guard refuses before draft creation even with no declared direction
    from tortoise import sense_making_routes as smr

    draft_calls: list[object] = []

    def _draft_spy(*a, **kw):
        draft_calls.append((a, kw))
        return ("draft-fake-id", True)

    with monkeypatch.context() as mp:
        mp.setattr(smr, "_declared_direction_for", lambda _pred: None)
        mp.setattr(smr, "_create_draft_entity", _draft_spy)
        for bad_draft in (
            {
                "draft_source": {"title": "Draft Prov", "kind": "product-strategy:component"},
                "draft_target": {"title": "Draft Cons", "kind": "product-strategy:component"},
                "predicate": "serves",
                "direction": "<-",
            },
            {
                "draft_source": {"title": "Draft Prov 2", "kind": "product-strategy:component"},
                "draft_target": {"title": "Draft Cons 2", "kind": "product-strategy:component"},
                "predicate": "coherence",
                "label": "serves",
                "direction": "<-",
            },
            *(
                {
                    "draft_source": {"title": f"Draft Prov {folded}", "kind": "product-strategy:component"},
                    "draft_target": {"title": f"Draft Cons {folded}", "kind": "product-strategy:component"},
                    "predicate": "coherence",
                    "label": folded,
                    "direction": "<-",
                }
                for folded in ("ser-ves", "ser_ves", "se rves")
            ),
        ):
            resp = client.post("/v1/relations/link", json=bad_draft)
            assert resp.status_code == 422, (bad_draft, resp.text)
            assert "pins direction to '->'" in resp.text, resp.text
        assert draft_calls == [], draft_calls

    # pack coherence verb gatedBy with operator=None and operator=True
    for src, dst, op_flag in ((t1, d1, None), (t2, d2, True)):
        recorded.clear()
        body = {"from_id": src, "to_id": dst, "predicate": "gatedBy"}
        if op_flag is not None:
            body["operator"] = op_flag
        resp = client.post("/v1/relations/link", json=body)
        assert resp.status_code == 200, (body, resp.text)
        data = resp.json()
        assert data["operator_id"], data
        assert data["result"]["is_operator"] is True, data
        assert recorded == [1], recorded


def test_mitigate_coherence_operator_reuses_and_preserves_direction(sense_making_client, monkeypatch):
    """#17362: /v1/relations/mitigate supports coherence with strict identity, canonical labels, warnings, and zero bare-edge reads."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    sdk = seed_sdk()
    try:
        prov = sdk.create_entity("object", "Auth Service", objectKind="product-strategy:component")["node"]["id"]
        cons = sdk.create_entity("object", "Checkout API", objectKind="product-strategy:component")["node"]["id"]
        epic = sdk.create_entity("object", "Payments Epic", objectKind="dev:epic")["node"]["id"]
        issue = sdk.create_entity("object", "Refund Worker", objectKind="dev:issue")["node"]["id"]
        fresh_a = sdk.create_entity("object", "Search Index", objectKind="product-strategy:component")["node"]["id"]
        fresh_b = sdk.create_entity("object", "Catalog API", objectKind="product-strategy:component")["node"]["id"]
        dep_a = sdk.create_entity("object", "Billing API", objectKind="dev:software")["node"]["id"]
        dep_b = sdk.create_entity("object", "Ledger DB", objectKind="dev:database")["node"]["id"]
        multi_a = sdk.create_entity("object", "Gateway", objectKind="dev:software")["node"]["id"]
        multi_b = sdk.create_entity("object", "Cache", objectKind="dev:software")["node"]["id"]
        warn_a = sdk.create_entity("object", "Claim A", objectKind="core:Object")["node"]["id"]
        warn_b = sdk.create_entity("object", "Claim B", objectKind="core:Object")["node"]["id"]

        serves_op_id = sdk.link_entities("serves", prov, cons)["id"]
        decomp_op_id = sdk.link_entities("decomposesInto", epic, issue, operator=True)["id"]
        # Multi-label coherence operators on the same pair (including IMPL-labeled and unlabelled)
        op_aaa = sdk._create_operator("coherence", multi_a, [multi_b], label="AAA", direction="<-")["id"]
        op_bbb = sdk._create_operator("coherence", multi_a, [multi_b], label="BBB", direction="->")["id"]
        op_impl_lbl = sdk._create_operator("coherence", multi_a, [multi_b], label="IMPL", direction="->")["id"]
        op_unlbl = sdk._create_operator("coherence", multi_a, [multi_b], label=None, direction="<-")["id"]
        g_cls = type(sdk._get_proj().g)
    finally:
        sdk.close()

    # Spy on ro_query to prove no bare `:coherence` lookup ever executes during coherence mitigation.
    seen_queries: list[str] = []
    orig_ro_query = g_cls.ro_query

    def _spy_ro_query(self, q, *args, **kwargs):
        seen_queries.append(str(q))
        return orig_ro_query(self, q, *args, **kwargs)

    monkeypatch.setattr(g_cls, "ro_query", _spy_ro_query)

    # 1. Existing `serves` coherence operator: omitted label & noncanonical `SERVES` reuse it, preserving `->`.
    r1 = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": prov,
            "target_id": cons,
            "mechanism": "coherence",
            "reason": "Regional failover bypasses Auth Service cache",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["operator_id"] == serves_op_id
    assert d1["operator_created"] is False
    assert d1["note"] is None
    assert d1["mitigation"] and d1["mitigation"].get("id")

    r1_case = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": prov,
            "target_id": cons,
            "mechanism": "coherence",
            "label": "SERVES",
            "reason": "Noncanonical SERVES casing must reuse canonical serves operator",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r1_case.status_code == 200, r1_case.text
    assert r1_case.json()["operator_id"] == serves_op_id
    assert r1_case.json()["operator_created"] is False

    # 2. Existing `<-` coherence operator (`decomposesInto`): omitted, canonical, and case-variant labels reuse it.
    for extra in ({}, {"label": "decomposesInto"}, {"label": "DecomposesInto"}):
        resp = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": epic,
                "target_id": issue,
                "mechanism": "coherence",
                "reason": "Optional batch job",
                "charge": "decrease",
                "magnitude": "slight",
                **extra,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["operator_id"] == decomp_op_id
        assert data["operator_created"] is False
        assert data["note"] is None

    # 3. Fresh pair with `mechanism='coherence', label='serves'` creates one `->` coherence operator.
    r4 = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": fresh_a,
            "target_id": fresh_b,
            "mechanism": "coherence",
            "label": "serves",
            "reason": "Fallback SQL search covers outages",
            "charge": "decrease",
            "magnitude": "strong",
        },
    )
    assert r4.status_code == 200, r4.text
    d4 = r4.json()
    assert d4["operator_created"] is True
    fresh_op_id = d4["operator_id"]
    assert fresh_op_id

    # 4. Fresh `dependsOn` coherence operator derives `<-` direction and `semantics` basis.
    r_dep = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": dep_a,
            "target_id": dep_b,
            "mechanism": "coherence",
            "label": "dependsOn",
            "reason": "Read replica covers stale reporting queries",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_dep.status_code == 200, r_dep.text
    dep_op_id = r_dep.json()["operator_id"]
    assert r_dep.json()["operator_created"] is True

    # 5. Multi-label pair: omitting both operator_id and label returns 422; explicit operator_id targets exact bridge.
    r_ambig = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": multi_a,
            "target_id": multi_b,
            "mechanism": "coherence",
            "reason": "Ambiguous request must not pick AAA arbitrarily",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_ambig.status_code == 422, r_ambig.text
    assert "disambiguate" in r_ambig.text.lower()

    for target_op_id in (op_unlbl, op_impl_lbl, op_bbb):
        r_exact = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": multi_a,
                "target_id": multi_b,
                "mechanism": "coherence",
                "operator_id": target_op_id,
                "reason": f"Targeted mitigation on {target_op_id}",
                "charge": "decrease",
                "magnitude": "slight",
            },
        )
        assert r_exact.status_code == 200, r_exact.text
        assert r_exact.json()["operator_id"] == target_op_id
        assert r_exact.json()["operator_created"] is False

    # Wrong pair / wrong mechanism -> 422; unknown operator_id -> 404.
    assert client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": prov,
            "target_id": cons,
            "mechanism": "coherence",
            "operator_id": op_aaa,
            "reason": "Wrong pair",
            "charge": "decrease",
            "magnitude": "slight",
        },
    ).status_code == 422
    assert client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": multi_a,
            "target_id": multi_b,
            "mechanism": "IMPL",
            "operator_id": op_aaa,
            "reason": "Wrong mechanism",
            "charge": "decrease",
            "magnitude": "slight",
        },
    ).status_code == 422
    assert client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": multi_a,
            "target_id": multi_b,
            "mechanism": "coherence",
            "operator_id": "op-does-not-exist",
            "reason": "Unknown operator",
            "charge": "decrease",
            "magnitude": "slight",
        },
    ).status_code == 404

    # 6. Conflicting mechanism label (`supports` on `coherence`) stays warn-and-write and surfaces note.
    r_warn = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": warn_a,
            "target_id": warn_b,
            "mechanism": "coherence",
            "label": "supports",
            "reason": "Test warn-and-write mechanism mismatch surfacing",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_warn.status_code == 200, r_warn.text
    assert r_warn.json()["note"] and "contradicts" in r_warn.json()["note"].lower()

    # Stop spying before verification queries run.
    monkeypatch.undo()
    assert not any(":coherence" in q for q in seen_queries), [q for q in seen_queries if ":coherence" in q]

    sdk_chk = seed_sdk()
    try:
        g = sdk_chk._get_proj().g
        rows = g.ro_query(
            "MATCH (op:Point {is_operator: true}) WHERE op.id IN $ids "
            "RETURN op.id, op.op_type, op.direction, op.label, op.direction_basis",
            params={"ids": [serves_op_id, decomp_op_id, fresh_op_id, dep_op_id]},
        ).result_set
        by_id = {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}
        assert by_id[serves_op_id][:3] == ("coherence", "->", "serves")
        assert by_id[decomp_op_id][:3] == ("coherence", "<-", "decomposesInto")
        assert by_id[fresh_op_id][:3] == ("coherence", "->", "serves")
        assert by_id[dep_op_id] == ("coherence", "<-", "dependsOn", "semantics")
        serves_count = g.ro_query(
            "MATCH (s {id:$sid})-[:INPUT]->(op:Point {is_operator: true, op_type: 'coherence', label: 'serves'})-[:IMPL]->(t {id:$tid}) "
            "RETURN count(op)",
            params={"sid": prov, "tid": cons},
        ).result_set
        assert serves_count[0][0] == 1
        impl_twins = g.ro_query(
            "MATCH (s)-[:INPUT]->(op:Point {is_operator: true, op_type: 'IMPL'})-[:IMPL]->(t) "
            "WHERE s.id IN $sids AND t.id IN $tids RETURN count(op)",
            params={"sids": [prov, epic, fresh_a, dep_a], "tids": [cons, issue, fresh_b, dep_b]},
        ).result_set
        assert impl_twins[0][0] == 0
    finally:
        sdk_chk.close()


def test_mitigate_explicit_id_arity_direct_edges_and_ambiguity(sense_making_client):
    """#17362 R2: explicit IDs leave unrelated direct edges intact, reject multi-target operators, and ambiguity ignores ranking."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    sdk = seed_sdk()
    try:
        # 1. Explicit operator_id on IMPL and NAND with active direct edge labelled D
        src_impl = sdk.create_entity("point", "Source IMPL", status="live")["node"]["id"]
        dst_impl = sdk.create_entity("point", "Target IMPL", status="live")["node"]["id"]
        op_impl_a = sdk._create_operator("IMPL", src_impl, [dst_impl], label="A", direction="->")["id"]
        sdk.link_entities("IMPL", src_impl, dst_impl, operator=False, direction="->", label="D")

        src_nand = sdk.create_entity("point", "Source NAND", status="live")["node"]["id"]
        dst_nand = sdk.create_entity("point", "Target NAND", status="live")["node"]["id"]
        op_nand_a = sdk._create_operator("NAND", src_nand, [dst_nand], label="A", direction="->")["id"]
        sdk.link_entities("NAND", src_nand, dst_nand, operator=False, direction="->", label="D")

        # 2. Multi-target coherence operator (A -> [B, C])
        mt_a = sdk.create_entity("object", "Service A", objectKind="dev:software")["node"]["id"]
        mt_b = sdk.create_entity("object", "Store B", objectKind="dev:database")["node"]["id"]
        mt_c = sdk.create_entity("object", "Store C", objectKind="dev:database")["node"]["id"]
        op_multi_target = sdk._create_operator(
            "coherence", mt_a, [mt_b, mt_c], label="dependsOn", semantics="dependsOn"
        )["id"]

        # 2b. Unlabelled multi-target IMPL operator (<->) coexisting with labelled single-pair sibling (A)
        mt2_a = sdk.create_entity("point", "MT2 Src", status="live")["node"]["id"]
        mt2_b = sdk.create_entity("point", "MT2 Dst B", status="live")["node"]["id"]
        mt2_c = sdk.create_entity("point", "MT2 Dst C", status="live")["node"]["id"]
        op_mt2_unlbl = sdk._create_operator(
            "IMPL", mt2_a, [mt2_b, mt2_c], direction="<->"
        )["id"]
        op_mt2_a = sdk._create_operator(
            "IMPL", mt2_a, [mt2_b], label="A", direction="->"
        )["id"]

        # 3. Live + draft coherence operators with distinct labels on one pair
        ld_a = sdk.create_entity("object", "App", objectKind="dev:software")["node"]["id"]
        ld_b = sdk.create_entity("object", "Queue", objectKind="dev:database")["node"]["id"]
        sdk._create_operator("coherence", ld_a, [ld_b], label="live", direction="->")
        op_draft_id = sdk._create_operator("coherence", ld_a, [ld_b], label="draft", direction="->")["id"]
        sdk._get_proj().g.query(
            "MATCH (op:Point {id:$oid}) SET op.status = 'draft'",
            params={"oid": op_draft_id},
        )

        # 4. IMPL pair with operators A and B plus active direct edge D
        amb_a = sdk.create_entity("point", "Amb Src", status="live")["node"]["id"]
        amb_b = sdk.create_entity("point", "Amb Dst", status="live")["node"]["id"]
        sdk._create_operator("IMPL", amb_a, [amb_b], label="A", direction="->")
        sdk._create_operator("IMPL", amb_a, [amb_b], label="B", direction="->")
        sdk.link_entities("IMPL", amb_a, amb_b, operator=False, direction="->", label="D")
    finally:
        sdk.close()

    # Explicit ID on IMPL and NAND leaves direct edge D untouched (direction == '->')
    for mech, sid, tid, oid in (
        ("IMPL", src_impl, dst_impl, op_impl_a),
        ("NAND", src_nand, dst_nand, op_nand_a),
    ):
        resp = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": sid,
                "target_id": tid,
                "mechanism": mech,
                "operator_id": oid,
                "reason": "Mitigate explicit operator only",
                "charge": "decrease",
                "magnitude": "slight",
            },
        )
        assert resp.status_code == 200, (mech, resp.text)
        assert resp.json()["operator_id"] == oid

    # Multi-target explicit operator_id (the exact UI payload) must not mutate the shared
    # operator; a pair-scoped single-pair bridge is created instead with zero mitigations
    # attached to the multi-target operator.
    r_mt = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": mt_a,
            "target_id": mt_b,
            "mechanism": "coherence",
            "operator_id": op_multi_target,
            "reason": "Must not mutate shared multi-target operator",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_mt.status_code == 200, r_mt.text
    mt_bridge_id = r_mt.json()["operator_id"]
    assert mt_bridge_id != op_multi_target
    assert r_mt.json()["operator_created"] is True
    assert "single-pair" in (r_mt.json().get("note") or "").lower()

    # Unlabelled multi-target operator_id (no label in payload) must not hijack labelled sibling A
    r_mt2 = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": mt2_a,
            "target_id": mt2_b,
            "mechanism": "IMPL",
            "operator_id": op_mt2_unlbl,
            "reason": "Must not hijack labelled sibling or mutate shared operator",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_mt2.status_code == 200, r_mt2.text
    mt2_bridge_id = r_mt2.json()["operator_id"]
    assert mt2_bridge_id not in (op_mt2_unlbl, op_mt2_a)
    assert r_mt2.json()["operator_created"] is True
    assert "single-pair" in (r_mt2.json().get("note") or "").lower()

    # Live + draft coherence operators with distinct labels refuse omitted selectors (422)
    r_ld = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": ld_a,
            "target_id": ld_b,
            "mechanism": "coherence",
            "reason": "Must not silently pick live over draft",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_ld.status_code == 422, r_ld.text
    assert "disambiguate" in r_ld.text.lower()

    # IMPL pair with operators A, B + direct edge D refuses omitted selectors (422) and keeps D active
    r_amb_dir = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": amb_a,
            "target_id": amb_b,
            "mechanism": "IMPL",
            "reason": "Must not promote D when A and B also exist",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_amb_dir.status_code == 422, r_amb_dir.text
    assert "disambiguate" in r_amb_dir.text.lower()

    sdk_chk = seed_sdk()
    try:
        g = sdk_chk._get_proj().g
        for rel, sid, tid in (
            ("IMPL", src_impl, dst_impl),
            ("NAND", src_nand, dst_nand),
            ("IMPL", amb_a, amb_b),
        ):
            rows = g.ro_query(
                f"MATCH (s)-[r:{rel}]->(t) "
                "WHERE coalesce(s.id, s.eventId) = $sid AND coalesce(t.id, t.eventId) = $tid "
                "AND coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
                "RETURN r.direction, r.label",
                params={"sid": sid, "tid": tid},
            ).result_set
            assert rows == [["->", "D"]], (rel, rows)
        mt_mits = g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": op_multi_target},
        ).result_set
        assert mt_mits[0][0] == 0
        bridge_rows = g.ro_query(
            "MATCH (op:Point {id:$oid})-[ro]->(t) WHERE ro.idx > 0 "
            "RETURN op.label, op.direction, count(ro)",
            params={"oid": mt_bridge_id},
        ).result_set
        assert bridge_rows == [["dependsOn", "<-", 1]], bridge_rows
        bridge_mits = g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": mt_bridge_id},
        ).result_set
        assert bridge_mits[0][0] == 1

        mt2_unlbl_mits = g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": op_mt2_unlbl},
        ).result_set
        assert mt2_unlbl_mits == [[0]], mt2_unlbl_mits
        mt2_a_mits = g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": op_mt2_a},
        ).result_set
        assert mt2_a_mits == [[0]], mt2_a_mits
        mt2_bridge_rows = g.ro_query(
            "MATCH (op:Point {id:$oid})-[ro]->(t) WHERE ro.idx > 0 "
            "RETURN coalesce(op.label, ''), op.direction, count(ro)",
            params={"oid": mt2_bridge_id},
        ).result_set
        assert mt2_bridge_rows == [["", "<->", 1]], mt2_bridge_rows
    finally:
        sdk_chk.close()

    # 5. Single operator A + direct edge D: omitted -> 422 (D stays '->'),
    #    explicit label='A' -> reuses A (D stays '->'), explicit label='D' -> promotes and neutralizes D.
    sdk_ad = seed_sdk()
    try:
        ad_a = sdk_ad.create_entity("point", "AD Src", status="live")["node"]["id"]
        ad_b = sdk_ad.create_entity("point", "AD Dst", status="live")["node"]["id"]
        op_ad_a = sdk_ad._create_operator("IMPL", ad_a, [ad_b], label="A", direction="->")["id"]
        sdk_ad.link_entities("IMPL", ad_a, ad_b, operator=False, direction="->", label="D")

        unlbl_a = sdk_ad.create_entity("point", "Unlbl Src", status="live")["node"]["id"]
        unlbl_b = sdk_ad.create_entity("point", "Unlbl Dst", status="live")["node"]["id"]
        op_unlbl_other = sdk_ad._create_operator("IMPL", unlbl_a, [unlbl_b], label="A", direction="->")["id"]
        sdk_ad.link_entities("IMPL", unlbl_a, unlbl_b, operator=False, direction="->")
    finally:
        sdk_ad.close()

    r_ad_amb = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": ad_a,
            "target_id": ad_b,
            "mechanism": "IMPL",
            "reason": "Ambiguous A + D",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_ad_amb.status_code == 422, r_ad_amb.text
    assert "disambiguate" in r_ad_amb.text.lower()

    r_ad_a = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": ad_a,
            "target_id": ad_b,
            "mechanism": "IMPL",
            "label": "A",
            "reason": "Explicit A must not neutralize D",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_ad_a.status_code == 200, r_ad_a.text
    assert r_ad_a.json()["operator_id"] == op_ad_a
    assert r_ad_a.json()["operator_created"] is False

    sdk_chk_ad = seed_sdk()
    try:
        rows_ad = sdk_chk_ad._get_proj().g.ro_query(
            "MATCH (s {id:$sid})-[r:IMPL]->(t {id:$tid}) "
            "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
            "RETURN r.direction, r.label",
            params={"sid": ad_a, "tid": ad_b},
        ).result_set
        assert rows_ad == [["->", "D"]], rows_ad
    finally:
        sdk_chk_ad.close()

    r_ad_d = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": ad_a,
            "target_id": ad_b,
            "mechanism": "IMPL",
            "label": "D",
            "reason": "Explicit D promotes and neutralizes D",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_ad_d.status_code == 200, r_ad_d.text
    assert r_ad_d.json()["operator_created"] is True

    r_unlbl = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": unlbl_a,
            "target_id": unlbl_b,
            "mechanism": "IMPL",
            "label": "",
            "reason": "Explicit empty label promotes unlabelled direct edge",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_unlbl.status_code == 200, r_unlbl.text
    assert r_unlbl.json()["operator_id"] != op_unlbl_other
    assert r_unlbl.json()["operator_created"] is True

    sdk_chk_final = seed_sdk()
    try:
        g_fin = sdk_chk_final._get_proj().g
        rows_ad_after = g_fin.ro_query(
            "MATCH (s {id:$sid})-[r:IMPL]->(t {id:$tid}) "
            "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
            "RETURN r.direction",
            params={"sid": ad_a, "tid": ad_b},
        ).result_set
        assert rows_ad_after == [["-"]], rows_ad_after
        rows_unlbl_after = g_fin.ro_query(
            "MATCH (s {id:$sid})-[r:IMPL]->(t {id:$tid}) "
            "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
            "RETURN r.direction",
            params={"sid": unlbl_a, "tid": unlbl_b},
        ).result_set
        assert rows_unlbl_after == [["-"]], rows_unlbl_after
        unlbl_a_mits = g_fin.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": op_unlbl_other},
        ).result_set
        assert unlbl_a_mits[0][0] == 0
    finally:
        sdk_chk_final.close()


def test_projected_direct_edges_preserve_literal_mechanism_labels_for_mitigation(sense_making_client):
    """#17362 R4: projected direct edges keep stored `r.label` distinct from absent labels."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    groups: dict[str, dict[str, str]] = {}
    sdk = seed_sdk()
    try:
        for mech in ("IMPL", "NAND"):
            # Pair 1: unlabelled operator + direct edge with literal label=mech
            g1 = sdk.create_entity("object", f"{mech} literal alpha", objectKind="core:goal")["node"]["id"]
            g2 = sdk.create_entity("object", f"{mech} literal beta", objectKind="core:goal")["node"]["id"]
            op_unlbl = sdk._create_operator(mech, g1, [g2], direction="->")["id"]
            sdk.link_entities(mech, g1, g2, operator=False, direction="->", label=mech)

            # Pair 2: operator with literal label=mech + unlabelled direct edge
            u1 = sdk.create_entity("object", f"{mech} unlbl alpha", objectKind="core:goal")["node"]["id"]
            u2 = sdk.create_entity("object", f"{mech} unlbl beta", objectKind="core:goal")["node"]["id"]
            op_lit = sdk._create_operator(mech, u1, [u2], label=mech, direction="->")["id"]
            sdk.link_entities(mech, u1, u2, operator=False, direction="->")

            groups[mech] = {
                "g1": g1, "g2": g2, "op_unlbl": op_unlbl,
                "u1": u1, "u2": u2, "op_lit": op_lit,
            }

        # Decision detail and neighborhood fixtures (direct literal "IMPL", unlabelled "IMPL", and operator)
        dec_id = sdk.create_entity("event", "Literal label decision", eventKind="decision")["node"]["id"]
        opt_id = sdk.create_entity("object", "Option A", objectKind="dev:software")["node"]["id"]
        claim_lit = sdk.create_entity("point", "Claim literal IMPL", status="live")["node"]["id"]
        claim_unlbl = sdk.create_entity("point", "Claim unlabelled IMPL", status="live")["node"]["id"]
        op_dec = sdk._create_operator("IMPL", claim_lit, [opt_id], direction="->")["id"]
        sdk.link_entities("consideredIn", opt_id, dec_id)
        sdk.link_entities("IMPL", claim_lit, opt_id, operator=False, direction="->", label="IMPL")
        sdk.link_entities("IMPL", claim_unlbl, opt_id, operator=False, direction="->")
    finally:
        sdk.close()

    # 1. Goals overview projection preserves literal vs absent direct labels and omits label on operators
    r_goals = client.get("/v1/sense-making/goals")
    assert r_goals.status_code == 200, r_goals.text
    goal_edges = r_goals.json()["edges"]

    for mech, ids in groups.items():
        lit_dir = [
            e for e in goal_edges
            if e["from_id"] == ids["g1"] and e["to_id"] == ids["g2"]
            and e["edge_kind"] == "direct" and e["mechanism"] == mech
        ]
        assert len(lit_dir) == 1, (mech, goal_edges)
        assert lit_dir[0]["predicate"] == mech
        assert lit_dir[0]["label"] == mech

        lit_op = [e for e in goal_edges if e["operator_id"] == ids["op_unlbl"]]
        assert len(lit_op) == 1, (mech, goal_edges)
        assert "label" not in lit_op[0]

        unlbl_dir = [
            e for e in goal_edges
            if e["from_id"] == ids["u1"] and e["to_id"] == ids["u2"]
            and e["edge_kind"] == "direct" and e["mechanism"] == mech
        ]
        assert len(unlbl_dir) == 1, (mech, goal_edges)
        assert unlbl_dir[0]["predicate"] == mech
        assert unlbl_dir[0]["label"] == ""

        unlbl_op = [e for e in goal_edges if e["operator_id"] == ids["op_lit"]]
        assert len(unlbl_op) == 1, (mech, goal_edges)
        assert "label" not in unlbl_op[0]

        # Mitigating with projected direct-edge label creates a distinct operator and neutralizes the direct edge
        r_mit_lit = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": ids["g1"],
                "target_id": ids["g2"],
                "mechanism": mech,
                "label": lit_dir[0]["label"],
                "reason": f"Promote literal {mech} direct edge",
                "charge": "decrease",
                "magnitude": "slight",
            },
        )
        assert r_mit_lit.status_code == 200, r_mit_lit.text
        lit_new_op = r_mit_lit.json()["operator_id"]
        assert lit_new_op != ids["op_unlbl"]
        assert r_mit_lit.json()["operator_created"] is True

        r_mit_unlbl = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": ids["u1"],
                "target_id": ids["u2"],
                "mechanism": mech,
                "label": unlbl_dir[0]["label"],
                "reason": f"Promote unlabelled {mech} direct edge",
                "charge": "decrease",
                "magnitude": "slight",
            },
        )
        assert r_mit_unlbl.status_code == 200, r_mit_unlbl.text
        unlbl_new_op = r_mit_unlbl.json()["operator_id"]
        assert unlbl_new_op != ids["op_lit"]
        assert r_mit_unlbl.json()["operator_created"] is True

        sdk_chk = seed_sdk()
        try:
            g = sdk_chk._get_proj().g
            lit_op_row = g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.label",
                params={"oid": lit_new_op},
            ).result_set
            assert lit_op_row == [[mech]], (mech, lit_op_row)
            lit_dir_rows = g.ro_query(
                f"MATCH (s {{id:$s}})-[r:{mech}]->(t {{id:$t}}) "
                "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
                "RETURN r.direction, r.label",
                params={"s": ids["g1"], "t": ids["g2"]},
            ).result_set
            assert lit_dir_rows == [["-", mech]], (mech, lit_dir_rows)
            unlbl_op_mits = g.ro_query(
                "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
                params={"oid": ids["op_unlbl"]},
            ).result_set
            assert unlbl_op_mits == [[0]], (mech, unlbl_op_mits)

            unlbl_dir_rows = g.ro_query(
                f"MATCH (s {{id:$s}})-[r:{mech}]->(t {{id:$t}}) "
                "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
                "RETURN r.direction, r.label",
                params={"s": ids["u1"], "t": ids["u2"]},
            ).result_set
            assert unlbl_dir_rows == [["-", None]], (mech, unlbl_dir_rows)
            lit_op_mits = g.ro_query(
                "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
                params={"oid": ids["op_lit"]},
            ).result_set
            assert lit_op_mits == [[0]], (mech, lit_op_mits)
        finally:
            sdk_chk.close()

    # 2. Decision detail and neighborhood projections preserve direct-edge labels and omit operator labels
    for endpoint in (
        f"/v1/sense-making/decisions/{dec_id}",
        f"/v1/sense-making/entities/{opt_id}/neighborhood",
    ):
        resp = client.get(endpoint)
        assert resp.status_code == 200, (endpoint, resp.text)
        proj_edges = resp.json()["edges"]

        lit_edges = [
            e for e in proj_edges
            if e["from_id"] == claim_lit and e["to_id"] == opt_id
            and e["edge_kind"] == "direct" and e["mechanism"] == "IMPL"
        ]
        assert len(lit_edges) == 1, (endpoint, proj_edges)
        assert lit_edges[0]["label"] == "IMPL"

        unlbl_edges = [
            e for e in proj_edges
            if e["from_id"] == claim_unlbl and e["to_id"] == opt_id
            and e["edge_kind"] == "direct" and e["mechanism"] == "IMPL"
        ]
        assert len(unlbl_edges) == 1, (endpoint, proj_edges)
        assert unlbl_edges[0]["label"] == ""

        op_edges = [e for e in proj_edges if e["operator_id"] == op_dec]
        assert len(op_edges) == 1, (endpoint, proj_edges)
        assert "label" not in op_edges[0]


def test_mitigate_padded_custom_labels_and_multi_target_candidates(sense_making_client):
    """#17362 R5: preserve padded custom labels verbatim and match requested multi-target pair."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    sdk = seed_sdk()
    try:
        # P2-1a: multi-target coherence operator labelled "  A  " + single-pair sibling "A"
        p_alpha = sdk.create_entity("object", "Pad Alpha", objectKind="dev:software")["node"]["id"]
        p_beta = sdk.create_entity("object", "Pad Beta", objectKind="dev:database")["node"]["id"]
        p_gamma = sdk.create_entity("object", "Pad Gamma", objectKind="dev:database")["node"]["id"]
        op_mt_padded = sdk._create_operator(
            "coherence", p_alpha, [p_beta, p_gamma], label="  A  ", direction="->"
        )["id"]
        op_sib_a = sdk._create_operator(
            "coherence", p_alpha, [p_beta], label="A", direction="->"
        )["id"]

        # P2-1b: direct IMPL edge labelled "  A  " + single-pair IMPL sibling "A"
        d_src = sdk.create_entity("point", "Direct Padded Src", status="live")["node"]["id"]
        d_dst = sdk.create_entity("point", "Direct Padded Dst", status="live")["node"]["id"]
        op_dir_sib_a = sdk._create_operator(
            "IMPL", d_src, [d_dst], label="A", direction="->"
        )["id"]
        sdk.link_entities("IMPL", d_src, d_dst, operator=False, direction="->", label="  A  ")

        # P2-2: multi-target coherence operator Alpha dependsOn [Beta, Gamma] + Unrelated
        alpha = sdk.create_entity("object", "Alpha", objectKind="dev:software")["node"]["id"]
        beta = sdk.create_entity("object", "Beta", objectKind="dev:database")["node"]["id"]
        gamma = sdk.create_entity("object", "Gamma", objectKind="dev:database")["node"]["id"]
        unrelated = sdk.create_entity("object", "Unrelated", objectKind="dev:database")["node"]["id"]
        op_mt = sdk._create_operator(
            "coherence", alpha, [beta, gamma], label="dependsOn", semantics="dependsOn"
        )["id"]

        # Self-support shapes: [a] -> a->a and [a, b] -> a->b with mitigations
        op_self = sdk._create_operator(
            "coherence", alpha, [alpha], label="A", direction="->"
        )["id"]
        sdk._mitigate_operator(op_self, "Self modifier", charge="decrease", magnitude="moderate")
        op_self_and_b = sdk._create_operator(
            "coherence", alpha, [alpha, beta], label="A", direction="->"
        )["id"]
        sdk._mitigate_operator(op_self_and_b, "Shared self modifier", charge="decrease", magnitude="moderate")
    finally:
        sdk.close()

    # P2-1a: omitting label with multi-target "  A  " must not hijack sibling "A"
    r_pad_mt = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": p_alpha,
            "target_id": p_beta,
            "mechanism": "coherence",
            "operator_id": op_mt_padded,
            "reason": "Preserve padded custom label on fallthrough",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_pad_mt.status_code == 200, r_pad_mt.text
    pad_bridge_id = r_pad_mt.json()["operator_id"]
    assert pad_bridge_id not in (op_mt_padded, op_sib_a)
    assert r_pad_mt.json()["operator_created"] is True

    # P2-1b: direct "  A  " + sibling "A" refuses omitted label (422), then promotes "  A  " verbatim
    r_dir_amb = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": d_src,
            "target_id": d_dst,
            "mechanism": "IMPL",
            "reason": "Must treat '  A  ' and 'A' as distinct labels",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_dir_amb.status_code == 422, r_dir_amb.text
    assert "disambiguate" in r_dir_amb.text.lower()

    sdk_mid = seed_sdk()
    try:
        dir_mid = sdk_mid._get_proj().g.ro_query(
            "MATCH (s {id:$s})-[r:IMPL]->(t {id:$t}) "
            "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
            "RETURN r.direction, r.label",
            params={"s": d_src, "t": d_dst},
        ).result_set
        assert dir_mid == [["->", "  A  "]], dir_mid
    finally:
        sdk_mid.close()

    r_dir_pad = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": d_src,
            "target_id": d_dst,
            "mechanism": "IMPL",
            "label": "  A  ",
            "reason": "Promote padded direct label verbatim",
            "charge": "decrease",
            "magnitude": "slight",
        },
    )
    assert r_dir_pad.status_code == 200, r_dir_pad.text
    dir_new_op = r_dir_pad.json()["operator_id"]
    assert dir_new_op != op_dir_sib_a
    assert r_dir_pad.json()["operator_created"] is True

    sdk_chk = seed_sdk()
    try:
        g = sdk_chk._get_proj().g
        pad_bridge_lbl = g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.label",
            params={"oid": pad_bridge_id},
        ).result_set
        assert pad_bridge_lbl == [["  A  "]], pad_bridge_lbl
        for untouched in (op_mt_padded, op_sib_a, op_dir_sib_a):
            mits = g.ro_query(
                "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
                params={"oid": untouched},
            ).result_set
            assert mits == [[0]], (untouched, mits)
        dir_new_lbl = g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.label",
            params={"oid": dir_new_op},
        ).result_set
        assert dir_new_lbl == [["  A  "]], dir_new_lbl
        dir_after = g.ro_query(
            "MATCH (s {id:$s})-[r:IMPL]->(t {id:$t}) "
            "WHERE coalesce(s.is_operator, false) = false AND coalesce(t.is_operator, false) = false "
            "RETURN r.direction, r.label",
            params={"s": d_src, "t": d_dst},
        ).result_set
        assert dir_after == [["-", "  A  "]], dir_after
    finally:
        sdk_chk.close()

    # P2-2: multi-target candidate requests select the requested target and reject unmatched pairs
    r_cand_beta = client.post(
        "/v1/relations/candidates",
        json={"from_id": alpha, "to_id": beta, "target_operator_id": op_mt},
    )
    assert r_cand_beta.status_code == 200, r_cand_beta.text
    jb = r_cand_beta.json()
    assert jb["y"]["id"] == beta
    assert jb["y"]["title"] == "Beta"
    assert "Beta" in jb["prompt"]
    assert "Gamma" not in jb["prompt"]

    r_cand_gamma = client.post(
        "/v1/relations/candidates",
        json={"from_id": alpha, "to_id": gamma, "target_operator_id": op_mt},
    )
    assert r_cand_gamma.status_code == 200, r_cand_gamma.text
    jg = r_cand_gamma.json()
    assert jg["y"]["id"] == gamma
    assert jg["y"]["title"] == "Gamma"
    assert "Gamma" in jg["prompt"]
    assert "Beta" not in jg["prompt"]
    assert all("Gamma" in c["preview"] for c in jg["candidates"])

    r_cand_bad = client.post(
        "/v1/relations/candidates",
        json={"from_id": alpha, "to_id": unrelated, "target_operator_id": op_mt},
    )
    assert r_cand_bad.status_code == 422, r_cand_bad.text

    # Self-support shapes: single-target [a] reports active_mitigation; [a, b] suppresses shared mitigation
    r_cand_self = client.post(
        "/v1/relations/candidates",
        json={"from_id": alpha, "to_id": alpha, "target_operator_id": op_self},
    )
    assert r_cand_self.status_code == 200, r_cand_self.text
    js = r_cand_self.json()
    assert js["x"]["id"] == alpha
    assert js["y"]["id"] == alpha
    assert js["active_mitigation"] is not None
    assert js["prompt"] == "Update relevance modifier"

    r_cand_self_b = client.post(
        "/v1/relations/candidates",
        json={"from_id": alpha, "to_id": beta, "target_operator_id": op_self_and_b},
    )
    assert r_cand_self_b.status_code == 200, r_cand_self_b.text
    jsb = r_cand_self_b.json()
    assert jsb["x"]["id"] == alpha
    assert jsb["y"]["id"] == beta
    assert jsb["active_mitigation"] is None
    assert jsb["prompt"] == "Add relevance modifier for Alpha on Beta"


def test_mitigate_and_candidates_reject_neutral_carriers(sense_making_client):
    """#17362 R8: reject neutral ('-') explicit, pre-mint, and resolved carriers."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    sdk = seed_sdk()
    try:
        a = sdk.create_entity("object", "Neut Alpha", objectKind="dev:software")["node"]["id"]
        b = sdk.create_entity("object", "Neut Beta", objectKind="dev:software")["node"]["id"]
        c = sdk.create_entity("object", "Neut Gamma", objectKind="dev:software")["node"]["id"]
        d = sdk.create_entity("object", "Neut Delta", objectKind="dev:software")["node"]["id"]

        # Neutral single-pair sibling + active multi-target operator on (a, b)
        neutral = sdk.link_entities("coherence", a, b, direction="-")["id"]
        active_mt = sdk._create_operator("coherence", a, [b, c], direction="->")["id"]
        # Neutral multi-target operator on (a, [c, d])
        neutral_mt = sdk._create_operator("coherence", a, [c, d], direction="-")["id"]
        # Polluted bridge on (c, d): neutral copy inserted before active copy
        p_neut = sdk._create_operator("coherence", c, [d], direction="-")["id"]
        p_act = sdk._create_operator("coherence", c, [d], direction="->")["id"]
    finally:
        sdk.close()

    # 1. Active multi-target fallback with neutral single-pair sibling -> 422, no dup, no mitigation
    r_mt_neut = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": a,
            "target_id": b,
            "operator_id": active_mt,
            "mechanism": "coherence",
            "reason": "Lower relevance",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_mt_neut.status_code == 422, r_mt_neut.text
    assert "neutral direction" in r_mt_neut.text.lower()

    # 2. Explicit neutral single-target operator_id -> 422
    r_exp_neut = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": a,
            "target_id": b,
            "operator_id": neutral,
            "mechanism": "coherence",
            "reason": "Lower relevance",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_exp_neut.status_code == 422, r_exp_neut.text
    assert "neutral direction" in r_exp_neut.text.lower()

    # 3. Explicit neutral multi-target operator_id -> 422, no single-pair bridge minted
    r_exp_mt_neut = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": a,
            "target_id": c,
            "operator_id": neutral_mt,
            "mechanism": "coherence",
            "reason": "Lower relevance",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_exp_mt_neut.status_code == 422, r_exp_mt_neut.text
    assert "neutral direction" in r_exp_mt_neut.text.lower()

    # 4. No-operator_id resolution against neutral single-pair sibling -> 422
    r_no_id_neut = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": a,
            "target_id": b,
            "mechanism": "coherence",
            "reason": "Lower relevance",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_no_id_neut.status_code == 422, r_no_id_neut.text
    assert "neutral direction" in r_no_id_neut.text.lower()

    # 5. Neutral declared predicate ('related' on coherence) -> 422, no operator minted
    r_decl_neut = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": b,
            "target_id": c,
            "mechanism": "coherence",
            "label": "related",
            "reason": "Neutral declared predicate",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_decl_neut.status_code == 422, r_decl_neut.text
    assert "neutral direction" in r_decl_neut.text.lower()

    # 6. Polluted bridge (neutral + active single-pair on (c, d)) -> prefers active, 200
    r_polluted = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": c,
            "target_id": d,
            "mechanism": "coherence",
            "reason": "Lower relevance on active sibling",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_polluted.status_code == 200, r_polluted.text
    assert r_polluted.json()["operator_id"] == p_act
    assert r_polluted.json()["operator_created"] is False

    # 7. Candidates endpoint rejects neutral target_operator_id -> 422
    r_cand_neut = client.post(
        "/v1/relations/candidates",
        json={"from_id": a, "to_id": b, "target_operator_id": neutral},
    )
    assert r_cand_neut.status_code == 422, r_cand_neut.text
    assert "neutral direction" in r_cand_neut.text.lower()

    sdk_chk = seed_sdk()
    try:
        from tortoise import decide_wiring

        proj = sdk_chk._get_proj()
        g = proj.g
        for untouched in (neutral, active_mt, neutral_mt, p_neut):
            mits = g.ro_query(
                "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
                params={"oid": untouched},
            ).result_set
            assert mits == [[0]], (untouched, mits)
        act_mits = g.ro_query(
            "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
            params={"oid": p_act},
        ).result_set
        assert act_mits == [[1]], act_mits
        ab_singles = decide_wiring.single_pair(
            decide_wiring.find_operators(proj, "coherence", a, b, None, any_label=True)
        )
        assert [row["id"] for row in ab_singles] == [neutral], ab_singles
        ac_singles = decide_wiring.single_pair(
            decide_wiring.find_operators(proj, "coherence", a, c, None, any_label=True)
        )
        assert ac_singles == [], ac_singles
        bc_ops = decide_wiring.find_operators(proj, "coherence", b, c, None, any_label=True)
        assert bc_ops == [], bc_ops
    finally:
        sdk_chk.close()


def test_mitigate_r9_neutral_predicates_legacy_dir_nonstring_and_padded_dir(sense_making_client):
    """#17362 R9: close neutral predicates, legacy bidirectional, non-string dir, and padded '-' parity."""
    client, org_state, seed_sdk = sense_making_client
    org_state["org"] = _base_org(membership_role="owner")

    sdk = seed_sdk()
    try:
        from tortoise import decide_wiring, live

        a = sdk.create_entity("object", "R9 Alpha", objectKind="dev:software")["node"]["id"]
        b = sdk.create_entity("object", "R9 Beta", objectKind="dev:software")["node"]["id"]
        c = sdk.create_entity("object", "R9 Gamma", objectKind="dev:software")["node"]["id"]
        d = sdk.create_entity("object", "R9 Delta", objectKind="dev:software")["node"]["id"]
        e = sdk.create_entity("object", "R9 Epsilon", objectKind="dev:software")["node"]["id"]
        f = sdk.create_entity("object", "R9 Zeta", objectKind="dev:epic")["node"]["id"]
        h = sdk.create_entity("object", "R9 Eta", objectKind="dev:issue")["node"]["id"]
        i = sdk.create_entity("object", "R9 Theta", objectKind="dev:software")["node"]["id"]

        # R9-F1: explicit single-target and multi-target operators labelled 'related' with direction='->'
        op_rel_st = sdk._create_operator("coherence", c, [d], label="related", direction="->")["id"]
        op_rel_mt = sdk._create_operator("coherence", c, [d, e], label="related", direction="->")["id"]
        # R9-F1: single-pair 'transacts' operator with direction='->' (for omitted-label resolution)
        op_tx_st = sdk._create_operator("coherence", d, [e], label="transacts", direction="->")["id"]
        # R9-F1: stored operator whose neutral semantics label is a case variant
        op_tx_case = sdk._create_operator("coherence", b, [c], label="transacts", direction="->")["id"]
        # R9-F1: retired-spelling label identity must stay verbatim (no rewrite to mutuallyExclusive)
        op_opp = sdk._create_operator("coherence", b, [d], label="opposes", direction="<->")["id"]
        g = sdk._get_proj().g
        g.query(
            "MATCH (op:Point {id:$oid}) SET op.label = 'Transacts'",
            params={"oid": op_tx_case},
        )
        # R9-F2: multi-target coherence operator with stored legacy 'bidirectional'
        op_bidi_mt = sdk._create_operator(
            "coherence", e, [f, h], direction="bidirectional"
        )["id"]
        g.query(
            "MATCH (op:Point {id:$oid}) SET op.direction = 'bidirectional'",
            params={"oid": op_bidi_mt},
        )
        # R9-F3: decomposesInto coherence operator with raw-written non-string direction ['-']
        op_list_dir = sdk._create_operator(
            "coherence", f, [h], label="decomposesInto", direction="<-"
        )["id"]
        g.query(
            "MATCH (op:Point {id:$oid}) SET op.direction = ['-']",
            params={"oid": op_list_dir},
        )
        # R9-F4: whitespace-padded ' - ' on both single-target and multi-target coherence operators
        op_pad_st = sdk._create_operator("coherence", h, [i], direction="->")["id"]
        op_pad_mt = sdk._create_operator("coherence", h, [i, a], direction="->")["id"]
        g.query(
            "MATCH (op:Point) WHERE op.id IN [$s, $m] SET op.direction = ' - '",
            params={"s": op_pad_st, "m": op_pad_mt},
        )
    finally:
        sdk.close()

    # R9-F1: fresh pair with neutral predicates across mechanisms -> 422, zero operators created
    for mech, lbl in (
        ("coherence", "transacts"),
        ("IMPL", "transacts"),
        ("coherence", "funds"),
        ("coherence", "Transacts"),
        ("coherence", "TRANSACTS"),
        ("coherence", " transacts "),
    ):
        resp = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": a,
                "target_id": b,
                "mechanism": mech,
                "label": lbl,
                "reason": "Neutral declared predicate",
                "charge": "decrease",
                "magnitude": "moderate",
            },
        )
        assert resp.status_code == 422, (mech, lbl, resp.text)
        assert "neutral" in resp.text.lower()

    # R9-F1: explicit single-target and multi-target 'related' (direction='->') -> 422 on mitigate & candidates
    for opid in (op_rel_st, op_rel_mt):
        r_m = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": c,
                "target_id": d,
                "operator_id": opid,
                "mechanism": "coherence",
                "reason": "Explicit related carrier",
                "charge": "decrease",
                "magnitude": "moderate",
            },
        )
        assert r_m.status_code == 422, (opid, r_m.text)
        assert "neutral predicate" in r_m.text.lower()
        r_c = client.post(
            "/v1/relations/candidates",
            json={"from_id": c, "to_id": d, "target_operator_id": opid},
        )
        assert r_c.status_code == 422, (opid, r_c.text)
        assert "neutral predicate" in r_c.text.lower()

    # R9-F1: omitted-label mitigation against single-pair 'transacts' operator -> 422
    r_tx_omit = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": d,
            "target_id": e,
            "mechanism": "coherence",
            "reason": "Omitted label on transacts",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_tx_omit.status_code == 422, r_tx_omit.text
    assert "neutral" in r_tx_omit.text.lower()

    # R9-F1: stored case-variant neutral predicate on /v1/relations/candidates -> 422
    r_c_tx_case = client.post(
        "/v1/relations/candidates",
        json={"from_id": b, "to_id": c, "target_operator_id": op_tx_case},
    )
    assert r_c_tx_case.status_code == 422, r_c_tx_case.text
    assert "neutral predicate" in r_c_tx_case.text.lower()

    # R9-F1: retired spelling 'opposes' is matched/reused, never rewritten or duplicated
    r_opp_exp = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": b,
            "target_id": d,
            "operator_id": op_opp,
            "mechanism": "coherence",
            "label": "opposes",
            "reason": "Explicit retired-spelling carrier",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_opp_exp.status_code == 200, r_opp_exp.text
    assert r_opp_exp.json()["operator_id"] == op_opp
    r_opp_omit = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": b,
            "target_id": d,
            "mechanism": "coherence",
            "label": "opposes",
            "reason": "Omitted-id retired-spelling carrier",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_opp_omit.status_code == 200, r_opp_omit.text
    assert r_opp_omit.json()["operator_id"] == op_opp
    assert r_opp_omit.json()["operator_created"] is False

    # R9-F2: legacy 'bidirectional' multi-target coherence preserves (True, True) as '<->'
    r_bidi = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": e,
            "target_id": f,
            "operator_id": op_bidi_mt,
            "mechanism": "coherence",
            "reason": "Preserve reverse propagation",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_bidi.status_code == 200, r_bidi.text
    new_bidi_id = r_bidi.json()["operator_id"]
    assert new_bidi_id != op_bidi_mt
    assert r_bidi.json()["operator_created"] is True

    # R9-F3: non-string stored direction ['-'] does not HTTP 500
    r_list = client.post(
        "/v1/relations/mitigate",
        json={
            "source_id": f,
            "target_id": h,
            "mechanism": "coherence",
            "label": "decomposesInto",
            "reason": "Non-string direction resilience",
            "charge": "decrease",
            "magnitude": "moderate",
        },
    )
    assert r_list.status_code == 200, r_list.text
    assert r_list.json()["operator_id"] == op_list_dir
    assert r_list.json()["operator_created"] is False
    dict_note = decide_wiring.direction_note({"id": "x", "direction": {"a": 1}}, "->")
    assert isinstance(dict_note, str) and "keeps its stored direction" in dict_note

    # R9-F4: whitespace-padded ' - ' is consistently admitted (matching live.direction_flows(' - ') == (True, True))
    for opid in (op_pad_st, op_pad_mt):
        r_cp = client.post(
            "/v1/relations/candidates",
            json={"from_id": h, "to_id": i, "target_operator_id": opid},
        )
        assert r_cp.status_code == 200, (opid, r_cp.text)
        r_mp = client.post(
            "/v1/relations/mitigate",
            json={
                "source_id": h,
                "target_id": i,
                "operator_id": opid,
                "mechanism": "coherence",
                "reason": "Consistent padded direction handling",
                "charge": "decrease",
                "magnitude": "moderate",
            },
        )
        assert r_mp.status_code == 200, (opid, r_mp.text)

    sdk_chk = seed_sdk()
    try:
        proj = sdk_chk._get_proj()
        g = proj.g
        for mech in ("coherence", "IMPL"):
            assert decide_wiring.find_operators(proj, mech, a, b, None, any_label=True) == []
        for untouched in (op_rel_st, op_rel_mt, op_tx_st, op_bidi_mt):
            mits = g.ro_query(
                "MATCH (op:Point {id:$oid})-[:mitigated_by]->(m) RETURN count(m)",
                params={"oid": untouched},
            ).result_set
            assert mits == [[0]], (untouched, mits)
        cd_singles = decide_wiring.single_pair(
            decide_wiring.find_operators(proj, "coherence", c, d, None, any_label=True)
        )
        assert [row["id"] for row in cd_singles] == [op_rel_st], cd_singles
        new_bidi_dir = g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.direction",
            params={"oid": new_bidi_id},
        ).result_set[0][0]
        assert new_bidi_dir == "<->", new_bidi_dir
        assert live.direction_flows(new_bidi_dir) == (True, True)
    finally:
        sdk_chk.close()






