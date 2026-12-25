"""#17125 (Decision D1-A): eager `coherence (<-)` for `dependsOn`, lazy `hasPart`, and dual-read readers."""
from __future__ import annotations

import contextlib
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
from tortoise.deprecation_cascade import _bare_children, _bare_parents
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.planning_cycles import effective_window_for_entity
from tortoise.probabilistic_supersession import _decision_downstream_review
from tortoise.relation_write import RELATION_OPERATOR, RELATION_STRUCTURAL, plan_relation_edges
from tortoise.sense_making import ReadVisibilityPolicy


class _DenySetPolicy(ReadVisibilityPolicy):
    def __init__(self, denied: set[str]):
        self._denied = set(denied)

    def allows_node(self, node_id: str) -> bool:
        return node_id not in self._denied


def _base_org(org_id: str = "team-17125") -> dict:
    return {
        "org_id": org_id,
        "key_id": "test-17125-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": org_id,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000017125",
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    db_file = str(tmp_path / "d1a.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    inst = TortoiseSDK(db_path=db_file, namespace="ns-17125")
    try:
        yield inst
    finally:
        inst.close()


@pytest.fixture
def hosted_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sm17125.db")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.test")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _override_org():
        return _base_org()

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk() -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace="team-17125")

    try:
        yield client, _seed_sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def test_sdk_d1a_dependson_eager_coherence_and_haspart_lazy(sdk):
    assert TortoiseSDK._scalar_relation_creates_operator("dependsOn") is True
    assert TortoiseSDK._scalar_relation_creates_operator("hasPart") is False

    api = sdk.create_entity("object", "Orders API", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "Orders DB", objectKind="dev:database")["node"]["id"]
    svc = sdk.create_entity("object", "Checkout", objectKind="product-strategy:component")["node"]["id"]
    mod = sdk.create_entity("object", "Cart", objectKind="product-strategy:component")["node"]["id"]
    mod2 = sdk.create_entity("object", "Pricing", objectKind="product-strategy:component")["node"]["id"]

    with pytest.raises(ValueError, match="carries the MEANING"):
        sdk.link_entities("dependsOn", api, db, operator=False)

    dep = sdk.link_entities("dependsOn", api, db)
    assert dep["is_operator"] is True
    assert dep["op_type"] == "coherence"
    assert dep["label"] == "dependsOn"
    assert dep["direction"] == "<-"
    assert dep["direction_basis"] == "semantics"
    g = sdk._get_proj().g
    assert g.ro_query(
        "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.direction_basis",
        params={"oid": dep["id"]},
    ).result_set == [["coherence", "dependsOn", "<-", "semantics"]]

    bare_hp = sdk.link_entities("hasPart", svc, mod)
    assert bare_hp.get("created") is True
    assert not bare_hp.get("is_operator")
    assert g.ro_query(
        "MATCH (a:Object {id:$a})-[r:hasPart]->(b:Object {id:$b}) RETURN count(r)",
        params={"a": svc, "b": mod},
    ).result_set == [[1]]

    op_hp = sdk.link_entities("hasPart", svc, mod2, operator=True)
    assert op_hp["is_operator"] is True
    assert op_hp["op_type"] == "coherence"
    assert g.ro_query(
        "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.direction_basis",
        params={"oid": op_hp["id"]},
    ).result_set == [["coherence", "hasPart", "<-", "semantics"]]


def test_plan_relation_edges_d1a_splits_dependson_and_haspart():
    idx = {
        "API": [("o_api", "dev:api")],
        "DB": [("o_db", "dev:database")],
        "Comp": [("o_comp", "product-strategy:component")],
        "Sub": [("o_sub", "product-strategy:component")],
    }
    edges, drops = plan_relation_edges(
        [
            {"src": "API", "dst": "DB", "predicate": "dependsOn"},
            {"src": "Comp", "dst": "Sub", "predicate": "hasPart"},
        ],
        idx,
    )
    assert drops == []
    by_pair = {(e.src_id, e.dst_id): e for e in edges}
    dep = by_pair[("o_api", "o_db")]
    assert dep.write_path == RELATION_OPERATOR
    assert dep.mechanism == "coherence"
    assert dep.label == "dependsOn"
    assert dep.direction == "<-"
    hp = by_pair[("o_comp", "o_sub")]
    assert hp.write_path == RELATION_STRUCTURAL
    assert hp.predicate == "hasPart"


def test_hosted_api_link_and_candidates_d1a(hosted_client):
    client, seed_sdk = hosted_client
    sdk = seed_sdk()
    try:
        api = sdk.create_entity("object", "Hosted API", objectKind="dev:api")["node"]["id"]
        db = sdk.create_entity("object", "Hosted DB", objectKind="dev:database")["node"]["id"]
        svc_a = sdk.create_entity("object", "Service A", objectKind="product-strategy:component")["node"]["id"]
        svc_b = sdk.create_entity("object", "Service B", objectKind="product-strategy:component")["node"]["id"]
        g_a = sdk.create_entity("object", "Goal A", objectKind="core:goal")["node"]["id"]
        g_b = sdk.create_entity("object", "Goal B", objectKind="core:goal")["node"]["id"]
        p_src = sdk.create_entity("object", "Platform", objectKind="dev:service")["node"]["id"]
        p_dst = sdk.create_entity("object", "Consumer", objectKind="dev:service")["node"]["id"]
        sdk.link_entities("serves", p_src, p_dst)
    finally:
        sdk.close()

    # Refusals on dependsOn
    assert client.post(
        "/v1/relations/link",
        json={"from_id": api, "to_id": db, "predicate": "dependsOn", "operator": False},
    ).status_code == 422
    assert client.post(
        "/v1/relations/link",
        json={"from_id": api, "to_id": db, "predicate": "dependsOn", "label": "wrong"},
    ).status_code == 422
    assert client.post(
        "/v1/relations/link",
        json={"from_id": api, "to_id": db, "predicate": "dependsOn", "confidence": 0.5},
    ).status_code == 422

    # Candidates advertise dependsOn as operator coherence (<-) and hasPart as structural
    cand = client.post("/v1/relations/candidates", json={"from_id": api, "to_id": db})
    assert cand.status_code == 200, cand.text
    by_pred = {c["predicate"]: c for c in cand.json()["candidates"]}
    assert by_pred["dependsOn"]["write_path"] == "operator"
    assert by_pred["dependsOn"]["mechanism"] == "coherence"
    assert by_pred["dependsOn"]["direction"] == "<-"
    assert by_pred["dependsOn"]["epistemic"] is True

    cand_obj = client.post("/v1/relations/candidates", json={"from_id": g_a, "to_id": g_b})
    assert cand_obj.status_code == 200, cand_obj.text
    by_pred_g = {c["predicate"]: c for c in cand_obj.json()["candidates"]}
    assert by_pred_g["dependsOn"]["write_path"] == "operator"
    assert by_pred_g["dependsOn"]["mechanism"] == "coherence"
    assert by_pred_g["dependsOn"]["direction"] == "<-"
    assert by_pred_g["hasPart"]["write_path"] == "structural"

    # Inverse coherence `serves` suppresses `dependsOn`
    cand_srv = client.post("/v1/relations/candidates", json={"from_id": p_dst, "to_id": p_src})
    assert cand_srv.status_code == 200, cand_srv.text
    assert "dependsOn" not in {c["predicate"] for c in cand_srv.json()["candidates"]}

    # Default dependsOn mints coherence operator; default hasPart stays structural; hasPart+operator=True promotes
    r_dep = client.post("/v1/relations/link", json={"from_id": api, "to_id": db, "predicate": "dependsOn"})
    assert r_dep.status_code == 200, r_dep.text
    assert r_dep.json()["operator_id"]

    r_hp_bare = client.post("/v1/relations/link", json={"from_id": svc_a, "to_id": svc_b, "predicate": "hasPart"})
    assert r_hp_bare.status_code == 200, r_hp_bare.text
    assert r_hp_bare.json()["operator_id"] is None

    r_hp_op = client.post(
        "/v1/relations/link",
        json={"from_id": svc_b, "to_id": svc_a, "predicate": "hasPart", "operator": True},
    )
    assert r_hp_op.status_code == 200, r_hp_op.text
    assert r_hp_op.json()["operator_id"]

    sdk_chk = seed_sdk()
    try:
        g = sdk_chk._get_proj().g
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction",
            params={"oid": r_dep.json()["operator_id"]},
        ).result_set == [["coherence", "dependsOn", "<-"]]
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction",
            params={"oid": r_hp_op.json()["operator_id"]},
        ).result_set == [["coherence", "hasPart", "<-"]]
    finally:
        sdk_chk.close()


def test_dual_read_probabilistic_supersession_dependson_coherence(sdk):
    d_base = sdk.create_entity("event", "Base decision", eventKind="decision", status="live")["node"]["id"]
    d_bare = sdk.create_entity("event", "Bare dependent", eventKind="decision", status="live")["node"]["id"]
    d_coh = sdk.create_entity("event", "Coherence dependent", eventKind="decision", status="live")["node"]["id"]
    d_draft = sdk.create_entity("event", "Draft-op dependent", eventKind="decision", status="live")["node"]["id"]
    d_ret = sdk.create_entity("event", "Retracted-op dependent", eventKind="decision", status="live")["node"]["id"]
    d_neut = sdk.create_entity("event", "Neutral-op dependent", eventKind="decision", status="live")["node"]["id"]

    # Legacy bare edge
    sdk._create_edge("dependsOn", d_bare, d_base)
    # Live coherence dependsOn operator
    op_live = sdk.link_entities("dependsOn", d_coh, d_base)["id"]
    # Draft, retracted, and neutral operators must be ignored
    sdk._create_operator("coherence", d_draft, [d_base], label="dependsOn", semantics="dependsOn", promote_source=False)
    g = sdk._get_proj().g
    op_ret = sdk.link_entities("dependsOn", d_ret, d_base)["id"]
    g.query("MATCH (op:Point {id:$oid}) SET op.status = 'retracted'", params={"oid": op_ret})
    op_neut = sdk._create_operator("coherence", d_neut, [d_base], label="dependsOn", direction="-")["id"]
    assert op_neut

    proj = sdk._get_proj()
    ids_all = {row["id"] for row in _decision_downstream_review(proj, d_base)}
    assert ids_all == {d_bare, d_coh}

    # Hiding the operator hides d_coh even though d_coh itself is visible
    ids_op_hidden = {
        row["id"] for row in _decision_downstream_review(proj, d_base, visibility=_DenySetPolicy({op_live}))
    }
    assert ids_op_hidden == {d_bare}

    # Hiding the endpoint hides d_coh
    ids_ep_hidden = {
        row["id"] for row in _decision_downstream_review(proj, d_base, visibility=_DenySetPolicy({d_coh}))
    }
    assert ids_ep_hidden == {d_bare}


def test_dual_read_deprecation_cascade_haspart_and_decomposesinto(sdk):
    whole = sdk.create_entity("object", "Whole", objectKind="product-strategy:component")["node"]["id"]
    c_bare = sdk.create_entity("object", "Bare child", objectKind="product-strategy:component")["node"]["id"]
    c_coh = sdk.create_entity("object", "Coherence hasPart child", objectKind="product-strategy:component")["node"]["id"]
    c_dec = sdk.create_entity("object", "DecomposesInto child", objectKind="product-strategy:component")["node"]["id"]
    c_draft = sdk.create_entity("object", "Draft child", objectKind="product-strategy:component")["node"]["id"]
    c_ret = sdk.create_entity("object", "Retracted child", objectKind="product-strategy:component")["node"]["id"]
    c_neut = sdk.create_entity("object", "Neutral child", objectKind="product-strategy:component")["node"]["id"]

    sdk.link_entities("hasPart", whole, c_bare)
    sdk.link_entities("hasPart", whole, c_coh, operator=True)
    sdk._create_operator("coherence", whole, [c_dec], label="decomposesInto", direction="<-")
    sdk._create_operator("coherence", whole, [c_draft], label="hasPart", semantics="hasPart", promote_source=False)
    op_ret = sdk.link_entities("hasPart", whole, c_ret, operator=True)["id"]
    sdk._get_proj().g.query("MATCH (op:Point {id:$oid}) SET op.status = 'retracted'", params={"oid": op_ret})
    sdk._create_operator("coherence", whole, [c_neut], label="hasPart", direction="-")

    proj = sdk._get_proj()
    assert set(_bare_children(proj, [whole])) == {(whole, c_bare), (whole, c_coh), (whole, c_dec)}
    assert set(_bare_parents(proj, [c_bare, c_coh, c_dec, c_draft, c_ret, c_neut])) == {
        (c_bare, whole),
        (c_coh, whole),
        (c_dec, whole),
    }


def test_dual_read_planning_cycles_coherence_inheritance(sdk):
    cycle = sdk.create_entity(
        "object", "Q1 2027", objectKind="product-strategy:planningCycle",
        validFrom="2027-01-01", validTo="2027-03-31",
    )["node"]["id"]
    e_bare = sdk.create_entity("object", "Bare goal", objectKind="core:goal")["node"]["id"]
    e_hp = sdk.create_entity("object", "Coh hasPart goal", objectKind="core:goal")["node"]["id"]
    e_dec = sdk.create_entity("object", "Coh dec goal", objectKind="core:goal")["node"]["id"]
    e_po = sdk.create_entity("object", "Coh partOf goal", objectKind="core:goal")["node"]["id"]
    e_pos = sdk.create_entity("object", "Coh partOfSprint goal", objectKind="core:goal")["node"]["id"]
    e_draft = sdk.create_entity("object", "Draft op goal", objectKind="core:goal")["node"]["id"]
    e_ret = sdk.create_entity("object", "Retracted op goal", objectKind="core:goal")["node"]["id"]
    e_neut = sdk.create_entity("object", "Neutral op goal", objectKind="core:goal")["node"]["id"]

    sdk.link_entities("hasPart", cycle, e_bare)
    sdk.link_entities("hasPart", cycle, e_hp, operator=True)
    sdk._create_operator("coherence", cycle, [e_dec], label="decomposesInto", direction="<-")
    sdk._create_operator("coherence", e_po, [cycle], label="partOf", direction="->")
    sdk._create_operator("coherence", e_pos, [cycle], label="partOfSprint", direction="->")
    sdk._create_operator("coherence", cycle, [e_draft], label="hasPart", semantics="hasPart", promote_source=False)
    op_ret = sdk.link_entities("hasPart", cycle, e_ret, operator=True)["id"]
    sdk._get_proj().g.query("MATCH (op:Point {id:$oid}) SET op.status = 'retracted'", params={"oid": op_ret})
    sdk._create_operator("coherence", cycle, [e_neut], label="hasPart", direction="-")

    for eid in (e_bare, e_hp, e_dec, e_po, e_pos):
        win = effective_window_for_entity(sdk, eid)
        assert win["cycleId"] == cycle, (eid, win)
        assert win["validFrom"] == "2027-01-01", (eid, win)
        assert win["validTo"] == "2027-03-31", (eid, win)

    for eid in (e_draft, e_ret, e_neut):
        win = effective_window_for_entity(sdk, eid)
        assert win["cycleId"] is None, (eid, win)
