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
from tortoise.relation_write import (
    RELATION_OPERATOR,
    RELATION_STRUCTURAL,
    apply_relation_edges,
    plan_relation_edges,
)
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
        svc_c = sdk.create_entity("object", "Service C", objectKind="product-strategy:component")["node"]["id"]
        svc_d = sdk.create_entity("object", "Service D", objectKind="product-strategy:component")["node"]["id"]
        g_a = sdk.create_entity("object", "Goal A", objectKind="core:goal")["node"]["id"]
        g_b = sdk.create_entity("object", "Goal B", objectKind="core:goal")["node"]["id"]
        p_src = sdk.create_entity("object", "Platform", objectKind="product-strategy:component")["node"]["id"]
        p_dst = sdk.create_entity("object", "Consumer", objectKind="product-strategy:component")["node"]["id"]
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

    r_hp_ws = client.post(
        "/v1/relations/link",
        json={"from_id": svc_c, "to_id": svc_d, "predicate": "hasPart", "operator": True, "label": "   "},
    )
    assert r_hp_ws.status_code == 200, r_hp_ws.text
    assert r_hp_ws.json()["operator_id"]

    sdk_chk = seed_sdk()
    try:
        g = sdk_chk._get_proj().g
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.semantics",
            params={"oid": r_dep.json()["operator_id"]},
        ).result_set == [["coherence", "dependsOn", "<-", "dependsOn"]]
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.semantics",
            params={"oid": r_hp_op.json()["operator_id"]},
        ).result_set == [["coherence", "hasPart", "<-", "hasPart"]]
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.semantics",
            params={"oid": r_hp_ws.json()["operator_id"]},
        ).result_set == [["coherence", "hasPart", "<-", "hasPart"]]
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


def test_r1_f1_custom_labels_persist_semantics_and_survive_replay(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    inst = TortoiseSDK(
        db_path=str(tmp_path / "f1.db"),
        namespace="ns-17125-f1",
        event_log_path=str(log_dir / "events.jsonl"),
    )
    try:
        d_base = inst.create_entity("event", "Base D", eventKind="decision", status="live")["node"]["id"]
        d_custom = inst.create_entity("event", "Custom D", eventKind="decision", status="live")["node"]["id"]
        whole = inst.create_entity("object", "Whole F1", objectKind="product-strategy:component")["node"]["id"]
        child = inst.create_entity("object", "Child F1", objectKind="product-strategy:component")["node"]["id"]
        child_ws = inst.create_entity("object", "Child WS", objectKind="product-strategy:component")["node"]["id"]
        cycle = inst.create_entity(
            "object", "Cycle F1", objectKind="product-strategy:planningCycle",
            validFrom="2027-04-01", validTo="2027-06-30",
        )["node"]["id"]
        member = inst.create_entity("object", "Member F1", objectKind="core:goal")["node"]["id"]

        dep_op = inst.link_entities("dependsOn", d_custom, d_base, label="requiresApproval")
        hp_op = inst.link_entities("hasPart", whole, child, operator=True, label="includesGoal")
        hp_ws = inst.link_entities("hasPart", whole, child_ws, operator=True, label="   ")
        cyc_op = inst.link_entities("hasPart", cycle, member, operator=True, label="includesGoal")

        assert dep_op["semantics"] == "dependsOn"
        assert dep_op["label"] == "requiresApproval"
        assert hp_op["semantics"] == "hasPart"
        assert hp_op["label"] == "includesGoal"
        assert hp_ws["semantics"] == "hasPart"
        assert hp_ws["label"] == "hasPart"
        assert cyc_op["semantics"] == "hasPart"
        assert cyc_op["label"] == "includesGoal"

        def _assert_all_readers() -> None:
            proj = inst._get_proj()
            g = proj.g
            assert g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.label, op.semantics",
                params={"oid": dep_op["id"]},
            ).result_set == [["requiresApproval", "dependsOn"]]
            assert g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.label, op.semantics",
                params={"oid": hp_op["id"]},
            ).result_set == [["includesGoal", "hasPart"]]
            assert g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.label, op.semantics",
                params={"oid": hp_ws["id"]},
            ).result_set == [["hasPart", "hasPart"]]
            assert g.ro_query(
                "MATCH (op:Point {id:$oid}) RETURN op.label, op.semantics",
                params={"oid": cyc_op["id"]},
            ).result_set == [["includesGoal", "hasPart"]]

            assert {r["id"] for r in _decision_downstream_review(proj, d_base)} == {d_custom}
            assert set(_bare_children(proj, [whole])) == {(whole, child), (whole, child_ws)}
            assert set(_bare_parents(proj, [child, child_ws])) == {(child, whole), (child_ws, whole)}
            assert effective_window_for_entity(inst, member)["cycleId"] == cycle

        _assert_all_readers()
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        _assert_all_readers()
    finally:
        inst.close()


def test_r1_f2_apply_relation_edges_preserves_semantics_direction_provenance(sdk, monkeypatch):
    api = sdk.create_entity("object", "Orders API F2", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "Orders DB F2", objectKind="dev:database")["node"]["id"]
    idx = {
        "Orders API F2": [(api, "dev:api")],
        "Orders DB F2": [(db, "dev:database")],
    }
    captured: list[dict] = []
    orig_create = sdk._create_operator

    def _spy(*args, **kwargs):
        res = orig_create(*args, **kwargs)
        captured.append(res)
        return res

    monkeypatch.setattr(sdk, "_create_operator", _spy)

    applied = apply_relation_edges(
        sdk,
        [{"src": "Orders API F2", "dst": "Orders DB F2", "predicate": "dependsOn"}],
        idx,
    )
    assert applied["drops"] == []
    assert applied["written"] == 1
    assert len(captured) == 1
    created_res = captured[0]
    assert created_res["direction"] == "<-"
    assert created_res["direction_basis"] == "semantics"
    assert created_res["semantics"] == "dependsOn"
    assert created_res.get("relation_declaration") is None

    g = sdk._get_proj().g
    op_id = applied["edges"][0]["operator_id"]
    assert g.ro_query(
        "MATCH (op:Point {id:$oid}) RETURN op.op_type, op.label, op.direction, op.direction_basis, op.semantics",
        params={"oid": op_id},
    ).result_set == [["coherence", "dependsOn", "<-", "semantics", "dependsOn"]]

    reapplied = apply_relation_edges(
        sdk,
        [{"src": "Orders API F2", "dst": "Orders DB F2", "predicate": "dependsOn"}],
        idx,
    )
    assert reapplied["drops"] == []
    assert reapplied["written"] == 1
    assert reapplied["edges"][0]["operator_id"] == op_id
    assert reapplied["edges"][0]["created"] is False

    # Genuine explicit caller direction still records explicit provenance.
    explicit_res = orig_create(
        "coherence", api, [db], label="dependsOn", direction="->", semantics="dependsOn",
    )
    assert explicit_res["direction"] == "->"
    assert explicit_res["direction_basis"] == "explicit"


def test_r1_f3_padded_neutral_excluded_and_non_neutral_admitted_across_readers(sdk):
    g = sdk._get_proj().g
    proj = sdk._get_proj()
    all_dirs = {
        "pad_sp": " - ",
        "pad_ws": "\t-\n",
        "back": "<-",
        "fwd": "->",
        "mut": "<->",
        "uni": "unidirectional",
        "bi": "bidirectional",
    }
    excluded = {"pad_sp", "pad_ws"}

    # 1. probabilistic_supersession
    d_base = sdk.create_entity("event", "Base F3", eventKind="decision", status="live")["node"]["id"]
    dec_by_tag: dict[str, str] = {}
    for tag, dtok in all_dirs.items():
        did = sdk.create_entity("event", f"Dep {tag}", eventKind="decision", status="live")["node"]["id"]
        op_id = sdk.link_entities("dependsOn", did, d_base)["id"]
        g.query("MATCH (op:Point {id:$oid}) SET op.direction = $d", params={"oid": op_id, "d": dtok})
        dec_by_tag[tag] = did
    expected_decs = {did for tag, did in dec_by_tag.items() if tag not in excluded}
    assert {r["id"] for r in _decision_downstream_review(proj, d_base)} == expected_decs

    # 2. deprecation_cascade
    whole = sdk.create_entity("object", "Whole F3", objectKind="product-strategy:component")["node"]["id"]
    child_by_tag: dict[str, str] = {}
    for tag, dtok in all_dirs.items():
        cid = sdk.create_entity("object", f"Child {tag}", objectKind="product-strategy:component")["node"]["id"]
        op_id = sdk.link_entities("hasPart", whole, cid, operator=True)["id"]
        g.query("MATCH (op:Point {id:$oid}) SET op.direction = $d", params={"oid": op_id, "d": dtok})
        child_by_tag[tag] = cid
    expected_children = {(whole, cid) for tag, cid in child_by_tag.items() if tag not in excluded}
    expected_parents = {(cid, whole) for tag, cid in child_by_tag.items() if tag not in excluded}
    assert set(_bare_children(proj, [whole])) == expected_children
    assert set(_bare_parents(proj, list(child_by_tag.values()))) == expected_parents

    # 3. planning_cycles (including padded neutral on earlier cycle not shadowing later active cycle)
    c_early = sdk.create_entity(
        "object", "Early Cycle", objectKind="product-strategy:planningCycle",
        validFrom="2027-01-01", validTo="2027-03-31",
    )["node"]["id"]
    c_late = sdk.create_entity(
        "object", "Late Cycle", objectKind="product-strategy:planningCycle",
        validFrom="2027-04-01", validTo="2027-06-30",
    )["node"]["id"]
    assert c_early < c_late

    for tag, dtok in all_dirs.items():
        gid = sdk.create_entity("object", f"Goal {tag}", objectKind="core:goal")["node"]["id"]
        op_id = sdk.link_entities("hasPart", c_early, gid, operator=True)["id"]
        g.query("MATCH (op:Point {id:$oid}) SET op.direction = $d", params={"oid": op_id, "d": dtok})
        win = effective_window_for_entity(sdk, gid)
        if tag in excluded:
            assert win["cycleId"] is None, (tag, win)
        else:
            assert win["cycleId"] == c_early, (tag, win)

    shadow_goal = sdk.create_entity("object", "Shadow Goal", objectKind="core:goal")["node"]["id"]
    op_shadow = sdk.link_entities("hasPart", c_early, shadow_goal, operator=True)["id"]
    g.query("MATCH (op:Point {id:$oid}) SET op.direction = ' - '", params={"oid": op_shadow})
    sdk.link_entities("hasPart", c_late, shadow_goal, operator=True)
    win_shadow = effective_window_for_entity(sdk, shadow_goal)
    assert win_shadow["cycleId"] == c_late, win_shadow


def test_r1_f4_planning_cycles_excludes_operator_members(sdk):
    cycle = sdk.create_entity(
        "object", "Cycle F4", objectKind="product-strategy:planningCycle",
        validFrom="2027-01-01", validTo="2027-03-31",
    )["node"]["id"]
    api = sdk.create_entity("object", "API F4", objectKind="dev:api")["node"]["id"]
    db = sdk.create_entity("object", "DB F4", objectKind="dev:database")["node"]["id"]
    dep_op_id = sdk.link_entities("dependsOn", api, db)["id"]
    sdk.link_entities("hasPart", cycle, dep_op_id, operator=True)
    win = effective_window_for_entity(sdk, dep_op_id)
    assert win["cycleId"] is None, win


def test_r2_f1_conflicting_labels_respect_canonical_semantics_before_and_after_replay(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r2f1.db"),
        namespace="ns-17125-r2f1",
        event_log_path=str(log_dir / "events.jsonl"),
    )
    try:
        d_base = inst.create_entity("event", "Base R2F1", eventKind="decision", status="live")["node"]["id"]
        d_dep = inst.create_entity("event", "Dep labeled hasPart", eventKind="decision", status="live")["node"]["id"]
        d_hp = inst.create_entity("event", "HasPart labeled dependsOn", eventKind="decision", status="live")["node"]["id"]
        d_leg = inst.create_entity("event", "Legacy dependsOn", eventKind="decision", status="live")["node"]["id"]

        cycle = inst.create_entity(
            "object", "Cycle R2F1", objectKind="product-strategy:planningCycle",
            validFrom="2027-07-01", validTo="2027-09-30",
        )["node"]["id"]
        g_dep = inst.create_entity("object", "Goal dep labeled hasPart", objectKind="core:goal")["node"]["id"]
        g_po = inst.create_entity("object", "Goal dep labeled partOf", objectKind="core:goal")["node"]["id"]
        g_hp = inst.create_entity("object", "Goal hasPart custom label", objectKind="core:goal")["node"]["id"]
        g_leg = inst.create_entity("object", "Goal legacy hasPart", objectKind="core:goal")["node"]["id"]
        comp_w = inst.create_entity("object", "Comp Whole R2F1", objectKind="product-strategy:component")["node"]["id"]
        comp_dep = inst.create_entity("object", "Comp Dep labeled hasPart", objectKind="product-strategy:component")["node"]["id"]
        comp_hp = inst.create_entity("object", "Comp HasPart labeled dependsOn", objectKind="product-strategy:component")["node"]["id"]

        inst.link_entities("dependsOn", d_dep, d_base, label="hasPart")
        inst.link_entities("hasPart", d_hp, d_base, operator=True, label="dependsOn")
        inst._create_operator("coherence", d_leg, [d_base], label="dependsOn", direction="<-")

        inst.link_entities("dependsOn", comp_w, comp_dep, label="hasPart")
        inst.link_entities("hasPart", comp_w, comp_hp, operator=True, label="dependsOn")

        inst.link_entities("dependsOn", cycle, g_dep, label="hasPart")
        inst.link_entities("dependsOn", g_po, cycle, label="partOf")
        inst.link_entities("hasPart", cycle, g_hp, operator=True, label="requiresDependency")
        inst._create_operator("coherence", cycle, [g_leg], label="hasPart", direction="<-")

        def _assert_semantics_precedence() -> None:
            proj = inst._get_proj()
            assert {r["id"] for r in _decision_downstream_review(proj, d_base)} == {d_dep, d_leg}
            assert set(_bare_children(proj, [d_dep, d_hp, comp_w, cycle])) == {
                (d_hp, d_base),
                (comp_w, comp_hp),
                (cycle, g_hp),
                (cycle, g_leg),
            }
            assert set(_bare_parents(proj, [d_base, comp_dep, comp_hp, g_dep, g_hp, g_leg])) == {
                (d_base, d_hp),
                (comp_hp, comp_w),
                (g_hp, cycle),
                (g_leg, cycle),
            }
            assert effective_window_for_entity(inst, g_dep)["cycleId"] is None
            assert effective_window_for_entity(inst, g_po)["cycleId"] is None
            assert effective_window_for_entity(inst, g_hp)["cycleId"] == cycle
            assert effective_window_for_entity(inst, g_leg)["cycleId"] == cycle

        _assert_semantics_precedence()
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        _assert_semantics_precedence()
    finally:
        inst.close()


def test_r1_f5_cascade_queries_use_index_scan_not_label_scan(sdk):
    proj = sdk._get_proj()
    g = proj.g
    w = sdk.create_entity("object", "W F5", objectKind="product-strategy:component")["node"]["id"]
    p = sdk.create_entity("object", "P F5", objectKind="product-strategy:component")["node"]["id"]
    d_base = sdk.create_entity("event", "Base F5", eventKind="decision", status="live")["node"]["id"]
    d_dep = sdk.create_entity("event", "Dep F5", eventKind="decision", status="live")["node"]["id"]
    sdk.link_entities("hasPart", w, p, operator=True)
    sdk.link_entities("dependsOn", d_dep, d_base)

    captured_cascade: list[tuple[str, dict | None]] = []
    captured_super: list[tuple[str, dict | None]] = []

    class _SpyGraph:
        def __init__(self, inner):
            self._inner = inner

        def query(self, q, params=None, **kwargs):
            if "is_operator: true" in q:
                captured_cascade.append((q, params))
            return self._inner.query(q, params=params, **kwargs)

        def ro_query(self, q, params=None, **kwargs):
            if "is_operator: true" in q:
                captured_super.append((q, params))
            return self._inner.ro_query(q, params=params, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _SpyProj:
        def __init__(self, inner, spy_g):
            self._inner = inner
            self.g = spy_g

        def __getattr__(self, name):
            return getattr(self._inner, name)

    spy_proj = _SpyProj(proj, _SpyGraph(g))

    _bare_children(spy_proj, [w])
    _bare_children(spy_proj, [w, p])
    _bare_parents(spy_proj, [p])
    _bare_parents(spy_proj, [w, p])

    assert len(captured_cascade) == 16, len(captured_cascade)
    for q, params in captured_cascade:
        plan = "\n".join(g.explain(q, params=params))
        assert "Node By Index Scan" in plan, (q, params, plan)
        assert "Node By Label Scan" not in plan, (q, params, plan)

    _decision_downstream_review(spy_proj, d_base)

    assert len(captured_super) == 1, len(captured_super)
    q_sup, params_sup = captured_super[0]
    plan_sup = "\n".join(g.explain(q_sup, params=params_sup))
    assert ("Node By Label and ID Scan" in plan_sup or "NodeByIdSeek" in plan_sup), (
        q_sup,
        params_sup,
        plan_sup,
    )
    assert "Node By Label Scan" not in plan_sup, (q_sup, params_sup, plan_sup)


def test_r3_p2_operator_dedup_respects_canonical_semantics_across_backends_and_replay(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r3p2.db"),
        namespace="ns-17125-r3p2",
        event_log_path=str(log_dir / "events.jsonl"),
    )
    try:
        # 1. FalkorDB + replay + idempotent retry
        a = inst.create_entity("event", "A", eventKind="decision", status="live")["node"]["id"]
        b = inst.create_entity("event", "B", eventKind="decision", status="live")["node"]["id"]
        hp_op = inst.link_entities("hasPart", a, b, operator=True, label="dependsOn")["id"]

        idx_ab = {"A": [(a, "decision")], "B": [(b, "decision")]}
        first = apply_relation_edges(
            inst, [{"src": "A", "dst": "B", "predicate": "dependsOn"}], idx_ab,
        )
        assert first["written"] == 1
        assert first["edges"][0]["created"] is True
        dep_op = first["edges"][0]["operator_id"]
        assert dep_op and dep_op != hp_op
        assert {r["id"] for r in _decision_downstream_review(inst._get_proj(), b)} == {a}

        retry = apply_relation_edges(
            inst, [{"src": "A", "dst": "B", "predicate": "dependsOn"}], idx_ab,
        )
        assert retry["written"] == 1
        assert retry["edges"][0]["created"] is False
        assert retry["edges"][0]["operator_id"] == dep_op

        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        assert {r["id"] for r in _decision_downstream_review(inst._get_proj(), b)} == {a}
        after_replay = apply_relation_edges(
            inst, [{"src": "A", "dst": "B", "predicate": "dependsOn"}], idx_ab,
        )
        assert after_replay["edges"][0]["created"] is False
        assert after_replay["edges"][0]["operator_id"] == dep_op

        # 2. Legacy label fallback (absent semantics)
        c = inst.create_entity("event", "C", eventKind="decision", status="live")["node"]["id"]
        d = inst.create_entity("event", "D", eventKind="decision", status="live")["node"]["id"]
        leg_op = inst._create_operator("coherence", c, [d], label="dependsOn", direction="<-")["id"]
        assert inst._find_live_binary_operator(
            "coherence", c, d, label="dependsOn", direction=None, semantics="dependsOn",
        ) == leg_op

        # 3. JSONL reconciliation (unprojected JSONL writes only)
        e = inst.create_entity("event", "E", eventKind="decision", status="live")["node"]["id"]
        f = inst.create_entity("event", "F", eventKind="decision", status="live")["node"]["id"]
        hp_j = inst.link_entities("hasPart", e, f, operator=True, label="dependsOn")["id"]
        g = inst._get_proj().g
        g.query("MATCH (o:Point {id:$oid}) DETACH DELETE o", params={"oid": hp_j})
        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", e, f, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None

        dep_j = inst.link_entities("dependsOn", e, f)["id"]
        g.query("MATCH (o:Point {id:$oid}) DETACH DELETE o", params={"oid": dep_j})
        assert inst._find_live_binary_operator(
            "coherence", e, f, label="dependsOn", direction=None, semantics="dependsOn",
        ) == dep_j

        g.query("MATCH (o:Point {id:$oid}) DETACH DELETE o", params={"oid": leg_op})
        assert inst._find_live_binary_operator(
            "coherence", c, d, label="dependsOn", direction=None, semantics="dependsOn",
        ) == leg_op

        # 4. PostgreSQL branch (mocked _pg_record_scope / _scoped_pg_record)
        monkeypatch.setattr(inst, "_pg_record_scope", lambda: ("org-1", "g-1"))

        def _pg_rows(rows):
            class _FakeCur:
                def execute(self, *_args, **_kwargs):
                    return None

                def fetchall(self):
                    return rows

            @contextlib.contextmanager
            def _ctx(_org_id):
                yield None, _FakeCur()

            return _ctx

        both_rows = [
            ("op_01", "coherence", "<-", "dependsOn", "live", False, {"semantics": "hasPart"}, 0, a),
            ("op_01", "coherence", "<-", "dependsOn", "live", False, {"semantics": "hasPart"}, 1, b),
            ("op_02", "coherence", "<-", "dependsOn", "live", False, {"semantics": "dependsOn"}, 0, a),
            ("op_02", "coherence", "<-", "dependsOn", "live", False, {"semantics": "dependsOn"}, 1, b),
        ]
        monkeypatch.setattr(inst, "_scoped_pg_record", _pg_rows(both_rows))
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == "op_02"

        monkeypatch.setattr(inst, "_scoped_pg_record", _pg_rows(both_rows[:2]))
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None

        legacy_pg_rows = [
            ("op_03", "coherence", "<-", "dependsOn", "live", False, {}, 0, a),
            ("op_03", "coherence", "<-", "dependsOn", "live", False, {}, 1, b),
        ]
        monkeypatch.setattr(inst, "_scoped_pg_record", _pg_rows(legacy_pg_rows))
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == "op_03"
    finally:
        inst.close()


def test_r4_p2_1_padded_and_malformed_semantics_parity_across_dedup_and_readers(sdk):
    proj = sdk._get_proj()
    g = proj.g

    # 1. Padded canonical semantics admit in both dedup and all 3 readers.
    a = sdk.create_entity("event", "A R4P21", eventKind="decision", status="live")["node"]["id"]
    b = sdk.create_entity("event", "B R4P21", eventKind="decision", status="live")["node"]["id"]
    dep_op = sdk.link_entities("dependsOn", a, b)["id"]
    sdk.update_knowledge(dep_op, semantics=" dependsOn ")
    idx_ab = {"A R4P21": [(a, "decision")], "B R4P21": [(b, "decision")]}
    retry = apply_relation_edges(
        sdk, [{"src": "A R4P21", "dst": "B R4P21", "predicate": "dependsOn"}], idx_ab,
    )
    assert retry["edges"][0]["created"] is False
    assert retry["edges"][0]["operator_id"] == dep_op
    assert {r["id"] for r in _decision_downstream_review(proj, b)} == {a}

    whole = sdk.create_entity("object", "Whole R4P21", objectKind="product-strategy:component")["node"]["id"]
    child = sdk.create_entity("object", "Child R4P21", objectKind="product-strategy:component")["node"]["id"]
    hp_op = sdk.link_entities("hasPart", whole, child, operator=True)["id"]
    sdk.update_knowledge(hp_op, semantics=" hasPart ")
    assert (whole, child) in set(_bare_children(proj, [whole]))
    assert (child, whole) in set(_bare_parents(proj, [child]))

    cycle = sdk.create_entity(
        "object", "Cycle R4P21", objectKind="product-strategy:planningCycle",
        validFrom="2027-10-01", validTo="2027-12-31",
    )["node"]["id"]
    goal = sdk.create_entity("object", "Goal R4P21", objectKind="core:goal")["node"]["id"]
    cyc_op = sdk.link_entities("hasPart", cycle, goal, operator=True)["id"]
    sdk.update_knowledge(cyc_op, semantics=" hasPart ")
    assert effective_window_for_entity(sdk, goal)["cycleId"] == cycle

    # 2. Malformed non-string (42) and whitespace-only ("   ") NEVER fall back to label.
    for tag, bad_val in (("int", 42), ("ws", "   ")):
        da = sdk.create_entity("event", f"DA {tag}", eventKind="decision", status="live")["node"]["id"]
        db = sdk.create_entity("event", f"DB {tag}", eventKind="decision", status="live")["node"]["id"]
        bad_dep = sdk.link_entities("dependsOn", da, db)["id"]
        sdk.update_knowledge(bad_dep, semantics=bad_val)
        assert _decision_downstream_review(proj, db) == [], (tag, bad_val)
        assert sdk._find_live_binary_operator(
            "coherence", da, db, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None
        applied = apply_relation_edges(
            sdk,
            [{"src": f"DA {tag}", "dst": f"DB {tag}", "predicate": "dependsOn"}],
            {f"DA {tag}": [(da, "decision")], f"DB {tag}": [(db, "decision")]},
        )
        assert applied["edges"][0]["created"] is True
        assert applied["edges"][0]["operator_id"] != bad_dep
        assert {r["id"] for r in _decision_downstream_review(proj, db)} == {da}

        cw = sdk.create_entity("object", f"CW {tag}", objectKind="product-strategy:component")["node"]["id"]
        cc = sdk.create_entity("object", f"CC {tag}", objectKind="product-strategy:component")["node"]["id"]
        bad_hp = sdk.link_entities("hasPart", cw, cc, operator=True)["id"]
        sdk.update_knowledge(bad_hp, semantics=bad_val)
        assert _bare_children(proj, [cw]) == [], (tag, bad_val)
        assert _bare_parents(proj, [cc]) == [], (tag, bad_val)

        cg = sdk.create_entity("object", f"CG {tag}", objectKind="core:goal")["node"]["id"]
        bad_cyc = sdk.link_entities("hasPart", cycle, cg, operator=True)["id"]
        sdk.update_knowledge(bad_cyc, semantics=bad_val)
        assert effective_window_for_entity(sdk, cg)["cycleId"] is None, (tag, bad_val)

        cp = sdk.create_entity("object", f"CP {tag}", objectKind="core:goal")["node"]["id"]
        bad_po = sdk._create_operator("coherence", cp, [cycle], label="partOf", direction="->")["id"]
        g.query("MATCH (op:Point {id:$oid}) SET op.semantics = $s", params={"oid": bad_po, "s": bad_val})
        assert effective_window_for_entity(sdk, cp)["cycleId"] is None, (tag, bad_val)


def test_r4_p2_2_update_knowledge_semantics_updates_and_clears_survive_reconciliation_and_replay(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r4p22.db"),
        namespace="ns-17125-r4p22",
        event_log_path=str(log_dir / "events.jsonl"),
    )
    try:
        a = inst.create_entity("event", "A R4P22", eventKind="decision", status="live")["node"]["id"]
        b = inst.create_entity("event", "B R4P22", eventKind="decision", status="live")["node"]["id"]
        c = inst.create_entity("event", "C R4P22", eventKind="decision", status="live")["node"]["id"]
        d = inst.create_entity("event", "D R4P22", eventKind="decision", status="live")["node"]["id"]

        # Update direction: hasPart -> dependsOn
        hp_op = inst.link_entities("hasPart", a, b, operator=True, label="dependsOn")["id"]
        inst.update_knowledge(hp_op, semantics="dependsOn")
        assert {r["id"] for r in _decision_downstream_review(inst._get_proj(), b)} == {a}
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == hp_op

        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == hp_op
        monkeypatch.undo()

        # Clear direction: dependsOn (labeled hasPart) -> semantics=None falls back to hasPart
        dep_op = inst.link_entities("dependsOn", c, d, label="hasPart")["id"]
        inst.update_knowledge(dep_op, semantics=None)
        assert _decision_downstream_review(inst._get_proj(), d) == []
        assert set(_bare_children(inst._get_proj(), [c])) == {(c, d)}

        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        g = proj.g
        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.semantics", params={"oid": hp_op},
        ).result_set == [["dependsOn"]]
        assert {r["id"] for r in _decision_downstream_review(proj, b)} == {a}
        assert _bare_children(proj, [a]) == []

        assert g.ro_query(
            "MATCH (op:Point {id:$oid}) RETURN op.semantics", params={"oid": dep_op},
        ).result_set == [[None]]
        assert _decision_downstream_review(proj, d) == []
        assert set(_bare_children(proj, [c])) == {(c, d)}
    finally:
        inst.close()


def test_r4_p2_3_cached_candidate_with_pending_jsonl_revision_reconciles(tmp_path, monkeypatch):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r4p23.db"),
        namespace="ns-17125-r4p23",
        event_log_path=str(log_file),
    )
    try:
        # 1. Truncated journal (no creation snapshots repeated): pending lookup agrees
        #    with canonical replay semantics in both directions for all three event types.
        cases = (
            ("hasPart", "dependsOn", "dependsOn", "update", "dependsOn", True),
            ("hasPart", "dependsOn", "dependsOn", "clear", None, True),
            ("dependsOn", "hasPart", "hasPart", "update", "hasPart", True),
            ("dependsOn", "hasPart", "hasPart", "clear", None, True),
        )
        for idx, rev_kind in enumerate(("EntityMutated", "PointRevised", "OperatorAnnotated")):
            for c_idx, (src_pred, lbl, other_sem, trans, new_sem, _) in enumerate(cases):
                a = inst.create_entity("event", f"A {idx} {c_idx} {trans}", eventKind="decision", status="live")["node"]["id"]
                b = inst.create_entity("event", f"B {idx} {c_idx} {trans}", eventKind="decision", status="live")["node"]["id"]
                if src_pred == "hasPart":
                    op_id = inst.link_entities("hasPart", a, b, operator=True, label=lbl)["id"]
                else:
                    op_id = inst.link_entities("dependsOn", a, b, label=lbl)["id"]

                # Truncate journal so no creation snapshot is repeated.
                log_file.write_text("", encoding="utf-8")
                monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
                assert inst._find_live_binary_operator(
                    "coherence", a, b, label=lbl, direction=None, semantics=src_pred,
                ) == op_id, (rev_kind, src_pred, trans, "before-src")
                assert inst._find_live_binary_operator(
                    "coherence", a, b, label=lbl, direction=None, semantics=other_sem,
                ) is None, (rev_kind, src_pred, trans, "before-other")

                if rev_kind == "EntityMutated":
                    ev = {
                        "type": "EntityMutated",
                        "label": "Point",
                        "id": op_id,
                        "op": "revise",
                        "state": {"semantics": new_sem},
                    }
                else:
                    ev = {
                        "type": rev_kind,
                        "id": op_id,
                        "semantics": new_sem,
                    }
                log_file.write_text(json.dumps(ev) + "\n", encoding="utf-8")
                applied = rev_kind != "OperatorAnnotated"
                expected_src = None if applied else op_id
                expected_other = op_id if applied else None
                assert inst._find_live_binary_operator(
                    "coherence", a, b, label=lbl, direction=None, semantics=src_pred,
                ) == expected_src, (rev_kind, src_pred, trans, "after-src")
                assert inst._find_live_binary_operator(
                    "coherence", a, b, label=lbl, direction=None, semantics=other_sem,
                ) == expected_other, (rev_kind, src_pred, trans, "after-other")
                monkeypatch.undo()
    finally:
        inst.close()

    # 2. Full journal: pending lookup, rebuild_all, fold(), check_consistency(),
    #    and both readers agree in both directions across all three event types.
    full_log_dir = tmp_path / "full_logs"
    full_log_dir.mkdir()
    full_log_file = full_log_dir / "events.jsonl"
    full = TortoiseSDK(
        db_path=str(tmp_path / "r4p23_full.db"),
        namespace="ns-17125-r4p23-full",
        event_log_path=str(full_log_file),
    )
    try:
        records = []
        for idx, rev_kind in enumerate(("EntityMutated", "PointRevised", "OperatorAnnotated")):
            for src_pred, lbl, other_sem in (
                ("hasPart", "dependsOn", "dependsOn"),
                ("dependsOn", "hasPart", "hasPart"),
            ):
                for trans, new_sem in (("update", other_sem), ("clear", None)):
                    a = full.create_entity("event", f"FA {idx} {src_pred} {trans}", eventKind="decision", status="live")["node"]["id"]
                    b = full.create_entity("event", f"FB {idx} {src_pred} {trans}", eventKind="decision", status="live")["node"]["id"]
                    if src_pred == "hasPart":
                        op_id = full.link_entities("hasPart", a, b, operator=True, label=lbl)["id"]
                    else:
                        op_id = full.link_entities("dependsOn", a, b, label=lbl)["id"]
                    if rev_kind == "EntityMutated":
                        ev = {
                            "type": "EntityMutated",
                            "label": "Point",
                            "id": op_id,
                            "op": "revise",
                            "state": {"semantics": new_sem},
                        }
                    else:
                        ev = {
                            "type": rev_kind,
                            "id": op_id,
                            "semantics": new_sem,
                        }
                    records.append((rev_kind, src_pred, lbl, other_sem, trans, new_sem, a, b, op_id, ev))

        with full_log_file.open("a", encoding="utf-8") as fh:
            for *_rest, ev in records:
                fh.write(json.dumps(ev) + "\n")

        monkeypatch.setattr(full, "_has_unprojected_jsonl_writes", lambda: True)
        for rev_kind, src_pred, lbl, other_sem, trans, _new_sem, a, b, op_id, _ev in records:
            applied = rev_kind != "OperatorAnnotated"
            assert full._find_live_binary_operator(
                "coherence", a, b, label=lbl, direction=None, semantics=src_pred,
            ) == (None if applied else op_id), (rev_kind, src_pred, trans, "full-pending-src")
            assert full._find_live_binary_operator(
                "coherence", a, b, label=lbl, direction=None, semantics=other_sem,
            ) == (op_id if applied else None), (rev_kind, src_pred, trans, "full-pending-other")
        monkeypatch.undo()

        events = [
            json.loads(line)
            for line in full_log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        folded = fold(events)

        full._get_proj()._rebuild_all_replay(str(full_log_dir), confirm_destructive=True)
        proj = full._get_proj()
        g = proj.g
        assert check_consistency(str(full_log_file), proj)["ok"] is True

        for rev_kind, src_pred, lbl, other_sem, trans, new_sem, a, b, op_id, _ev in records:
            applied = rev_kind != "OperatorAnnotated"
            expected_prop = new_sem if applied else src_pred
            got_prop = g.ro_query(
                "MATCH (o:Point {id:$oid}) RETURN o.semantics", params={"oid": op_id},
            ).result_set[0][0]
            assert got_prop == expected_prop, (rev_kind, src_pred, trans, got_prop)
            assert folded[op_id].get("semantics") == expected_prop, (rev_kind, src_pred, trans)

            eff_pred = other_sem if applied else src_pred
            assert full._find_live_binary_operator(
                "coherence", a, b, label=lbl, direction=None, semantics=src_pred,
            ) == (None if applied else op_id), (rev_kind, src_pred, trans, "rebuilt-src")
            assert full._find_live_binary_operator(
                "coherence", a, b, label=lbl, direction=None, semantics=other_sem,
            ) == (op_id if applied else None), (rev_kind, src_pred, trans, "rebuilt-other")

            downstream = {r["id"] for r in _decision_downstream_review(proj, b)}
            children = set(_bare_children(proj, [a]))
            if eff_pred == "dependsOn":
                assert downstream == {a}, (rev_kind, src_pred, trans)
                assert (a, b) not in children, (rev_kind, src_pred, trans)
            else:
                assert a not in downstream, (rev_kind, src_pred, trans)
                assert (a, b) in children, (rev_kind, src_pred, trans)
    finally:
        full.close()


def test_r5_p2_1_ordinary_point_semantics_survives_rebuild_and_consistency(tmp_path):
    from tortoise.consistency import check_consistency
    from tortoise.projection.entities import _EntityHandlers

    assert "semantics" in _EntityHandlers._POINT_DECLARED_PROPS
    assert "semantics" not in _EntityHandlers._POINT_HANDLED

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r5p21.db"),
        namespace="ns-17125-r5p21",
        event_log_path=str(log_file),
    )
    try:
        pt = inst._create_point(
            "claim", "ordinary claim with semantics metadata", status="live", semantics="some metadata",
        )
        pt_id = pt["id"]
        a = inst.create_entity("event", "A R5P21", eventKind="decision", status="live")["node"]["id"]
        b = inst.create_entity("event", "B R5P21", eventKind="decision", status="live")["node"]["id"]
        op_id = inst.link_entities("dependsOn", a, b)["id"]

        g = inst._get_proj().g
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [["some metadata"]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True

        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        g = inst._get_proj().g
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [["some metadata"]]
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": op_id},
        ).result_set == [["dependsOn"]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True

        inst._update_point(pt_id, semantics="updated metadata")
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [["updated metadata"]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        g = inst._get_proj().g
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [["updated metadata"]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True

        inst._update_point(pt_id, semantics=None)
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [[None]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        g = inst._get_proj().g
        assert g.ro_query(
            "MATCH (n:Point {id:$id}) RETURN n.semantics", params={"id": pt_id},
        ).result_set == [[None]]
        assert check_consistency(str(log_file), inst._get_proj())["ok"] is True
    finally:
        inst.close()


def test_r5_p2_2_point_revised_semantics_rebuild_boundaries(tmp_path):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r5p22.db"),
        namespace="ns-17125-r5p22",
        event_log_path=str(log_file),
    )
    try:
        def _op_ev(oid: str, sem: str | None = None, *, include_sem: bool = True) -> dict:
            pt = {
                "id": oid,
                "content": f"coherence({oid})",
                "pointKind": "operator",
                "is_operator": True,
                "op_type": "coherence",
                "direction": "<-",
                "status": "live",
                "operator": {"op_type": "coherence", "inputs": ["s1", "t1"]},
            }
            if include_sem and sem is not None:
                pt["semantics"] = sem
            return {"type": "OperatorAdded", "point": pt}

        events = [
            {"type": "PointAdded", "point": {"id": "s1", "content": "s1", "pointKind": "statement", "status": "live"}},
            {"type": "PointAdded", "point": {"id": "t1", "content": "t1", "pointKind": "statement", "status": "live"}},
            # Case 1: later same-file creation writes semantics="serves" -> skip_semantics=True
            _op_ev("op-b1", "dependsOn"),
            {"type": "PointRevised", "id": "op-b1", "semantics": "hasPart"},
            _op_ev("op-b1", "serves"),
            # Case 2: later same-file creation omits semantics -> skip_semantics=False, carry-forward
            _op_ev("op-b2", "dependsOn"),
            {"type": "PointRevised", "id": "op-b2", "semantics": "hasPart"},
            _op_ev("op-b2", include_sem=False),
            # Case 3: delete -> recreate omitting semantics -> wiped to None
            _op_ev("op-b3", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "op-b3", "op": "delete"},
            _op_ev("op-b3", include_sem=False),
        ]
        log_file.write_text(
            "".join(json.dumps(ev) + "\n" for ev in events),
            encoding="utf-8",
        )
        folded = fold(events)
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        g = proj.g

        expected = {"op-b1": "serves", "op-b2": "hasPart", "op-b3": None}
        for oid, exp in expected.items():
            got = g.ro_query(
                "MATCH (o:Point {id:$oid}) RETURN o.semantics", params={"oid": oid},
            ).result_set[0][0]
            assert got == exp, (oid, got, exp)
            assert folded[oid].get("semantics") == exp, (oid, folded[oid], exp)

        assert check_consistency(str(log_file), proj)["ok"] is True
    finally:
        inst.close()


def test_r6_p2_1_entity_mutated_semantics_rebuild_boundaries(tmp_path):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r6p21.db"),
        namespace="ns-17125-r6p21",
        event_log_path=str(log_file),
    )
    try:
        def _pt_ev(pid: str, sem: str | None = None, *, include_sem: bool = True) -> dict:
            pt = {
                "id": pid,
                "content": f"point({pid})",
                "pointKind": "statement",
                "status": "live",
            }
            if include_sem:
                pt["semantics"] = sem
            return {"type": "PointAdded", "point": pt}

        events = [
            # Case 1: EntityMutated revise -> later PointAdded omitting semantics preserves "hasPart"
            _pt_ev("pt-em1", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-em1", "op": "revise", "state": {"semantics": "hasPart"}},
            _pt_ev("pt-em1", include_sem=False),
            # Case 2: EntityMutated clear (None) -> later PointAdded omitting semantics keeps None
            _pt_ev("pt-em2", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-em2", "op": "revise", "state": {"semantics": None}},
            _pt_ev("pt-em2", include_sem=False),
            # Case 3: EntityMutated revise -> later PointAdded writing "serves" wins
            _pt_ev("pt-em3", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-em3", "op": "revise", "state": {"semantics": "hasPart"}},
            _pt_ev("pt-em3", "serves"),
            # Case 4: EntityMutated revise -> delete -> recreate omitting semantics wipes to None
            _pt_ev("pt-em4", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-em4", "op": "revise", "state": {"semantics": "hasPart"}},
            {"type": "EntityMutated", "label": "Point", "id": "pt-em4", "op": "delete"},
            _pt_ev("pt-em4", include_sem=False),
        ]
        log_file.write_text(
            "".join(json.dumps(ev) + "\n" for ev in events),
            encoding="utf-8",
        )
        folded = fold(events)
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        g = proj.g

        expected = {
            "pt-em1": "hasPart",
            "pt-em2": None,
            "pt-em3": "serves",
            "pt-em4": None,
        }
        for pid, exp in expected.items():
            got = g.ro_query(
                "MATCH (n:Point {id:$pid}) RETURN n.semantics", params={"pid": pid},
            ).result_set[0][0]
            assert got == exp, (pid, got, exp)
            assert folded[pid].get("semantics") == exp, (pid, folded[pid], exp)

        assert check_consistency(str(log_file), proj)["ok"] is True
    finally:
        inst.close()


def test_r6_p2_2_operator_annotated_never_hides_live_operator(tmp_path, monkeypatch):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r6p22.db"),
        namespace="ns-17125-r6p22",
        event_log_path=str(log_file),
    )
    try:
        a = inst.create_entity("event", "A R6P22", eventKind="decision", status="live")["node"]["id"]
        b = inst.create_entity("event", "B R6P22", eventKind="decision", status="live")["node"]["id"]
        op_id = inst.link_entities("dependsOn", a, b)["id"]

        ann_ev = {
            "type": "OperatorAnnotated",
            "id": op_id,
            "status": "retracted",
            "direction": None,
            "is_operator": None,
            "semantics": "hasPart",
        }
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ann_ev) + "\n")

        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == op_id
        monkeypatch.undo()

        events = [
            json.loads(line)
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        folded = fold(events)
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) == op_id
        assert proj.g.ro_query(
            "MATCH (o:Point {id:$oid}) RETURN o.status, o.direction, o.is_operator, o.semantics",
            params={"oid": op_id},
        ).result_set == [["live", "<-", True, "dependsOn"]]
        assert folded[op_id].get("status") == "live"
        assert folded[op_id].get("semantics") == "dependsOn"
        assert check_consistency(str(log_file), proj)["ok"] is True
    finally:
        inst.close()


def test_r6_p2_3_record_projection_operator_annotated_allows_only_annotator_dims():
    from tortoise import record_projection as rp

    records = [
        {
            "type": "OperatorAnnotated",
            "ts": "2026-12-25T00:00:00+00:00",
            "id": "op-r6p23-1",
            "semantics": "hasPart",
            "annotator_confidence": 0.8,
            "status": "retracted",
        },
        {
            "type": "OperatorAnnotated",
            "ts": "2026-12-25T00:00:01+00:00",
            "id": "op-r6p23-2",
            "annotator_bias": 0.5,
            "semantics": "hasPart",
        },
    ]

    for rec in records:
        stmts = rp.mutations_for(rec, org_id="org-1", graph_id="g-1")
        for st in stmts:
            rendered = f"{st.sql} {st.params!r}"
            assert "semantics" not in rendered, rendered
            assert "annotator_confidence" not in rendered, rendered
            assert "retracted" not in rendered, rendered
            assert "status" not in st.sql, st.sql

    plan = rp.replay_plan(records, org_id="org-1", graph_id="g-1")
    point_stmts = [st for st in plan if not st.sql.startswith("INSERT INTO public.journal_event ")]
    assert point_stmts
    for st in point_stmts:
        rendered = f"{st.sql} {st.params!r}"
        assert "semantics" not in rendered, rendered
        assert "annotator_confidence" not in rendered, rendered
        assert "retracted" not in rendered, rendered
        assert "status" not in st.sql, st.sql
    assert any("annotator_bias" in st.sql and 0.5 in st.params for st in point_stmts)


def test_r6_p2_4_and_5_unwritable_semantics_creation_and_mutation_parity(tmp_path, monkeypatch):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r6p245.db"),
        namespace="ns-17125-r6p245",
        event_log_path=str(log_file),
    )
    try:
        def _pt_ev(pid: str, sem: object) -> dict:
            return {
                "type": "PointAdded",
                "point": {
                    "id": pid,
                    "content": f"point({pid})",
                    "pointKind": "statement",
                    "status": "live",
                    "semantics": sem,
                },
            }

        def _op_ev(oid: str, sem: object) -> dict:
            return {
                "type": "OperatorAdded",
                "point": {
                    "id": oid,
                    "content": f"coherence({oid})",
                    "pointKind": "operator",
                    "is_operator": True,
                    "op_type": "coherence",
                    "direction": "<-",
                    "label": "hasPart",
                    "status": "live",
                    "semantics": sem,
                    "operator": {"op_type": "coherence", "inputs": ["s-r6", "t-r6"]},
                },
            }

        events = [
            _pt_ev("s-r6", "metadata"),
            _pt_ev("t-r6", "metadata"),
            # Fresh creations with unwritable semantics -> omitted on graph and fold()
            _pt_ev("pt-nul", "x\u0000"),
            _pt_ev("pt-sur", "\ud800"),
            _pt_ev("pt-big", 2**70),
            # Re-emits over valid "dependsOn" -> preserved on graph and fold()
            _pt_ev("pt-re-nul", "dependsOn"),
            _pt_ev("pt-re-nul", "x\u0000"),
            _pt_ev("pt-re-sur", "dependsOn"),
            _pt_ev("pt-re-sur", "\ud800"),
            _pt_ev("pt-re-big", "dependsOn"),
            _pt_ev("pt-re-big", 2**70),
            # EntityMutated with unwritable semantics -> cleared to None on graph and fold()
            _pt_ev("pt-mut-nul", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-mut-nul", "op": "revise", "state": {"semantics": "x\u0000"}},
            _pt_ev("pt-mut-big", "dependsOn"),
            {"type": "EntityMutated", "label": "Point", "id": "pt-mut-big", "op": "revise", "state": {"semantics": 2**70}},
            # Operators with unwritable creation/re-emit semantics
            _op_ev("op-big", 2**70),
            _op_ev("op-re-big", "dependsOn"),
            _op_ev("op-re-big", 2**70),
        ]
        log_file.write_text(
            "".join(json.dumps(ev) + "\n" for ev in events),
            encoding="utf-8",
        )
        folded = fold(events)
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        g = proj.g

        expected = {
            "pt-nul": None,
            "pt-sur": None,
            "pt-big": None,
            "pt-re-nul": "dependsOn",
            "pt-re-sur": "dependsOn",
            "pt-re-big": "dependsOn",
            "pt-mut-nul": None,
            "pt-mut-big": None,
            "op-big": None,
            "op-re-big": "dependsOn",
        }
        for pid, exp in expected.items():
            got = g.ro_query(
                "MATCH (n:Point {id:$pid}) RETURN n.semantics", params={"pid": pid},
            ).result_set[0][0]
            assert got == exp, (pid, got, exp)
            assert folded[pid].get("semantics") == exp, (pid, folded[pid], exp)

        assert check_consistency(str(log_file), proj)["ok"] is True

        # Reconciliation agrees with rebuild for both operators (fresh unwritable & re-emit preserved).
        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", "s-r6", "t-r6", label="hasPart", direction=None, semantics="dependsOn",
        ) == "op-re-big"
        monkeypatch.undo()
        assert inst._find_live_binary_operator(
            "coherence", "s-r6", "t-r6", label="hasPart", direction=None, semantics="dependsOn",
        ) == "op-re-big"
    finally:
        inst.close()


def test_r7_p2_1_same_file_forward_revision_does_not_survive_rebuild(tmp_path):
    import json

    from tortoise.consistency import check_consistency
    from tortoise.projection import fold

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r7p21.db"),
        namespace="ns-17125-r7p21",
        event_log_path=str(log_file),
    )
    try:
        events = [
            {"type": "PointRevised", "id": "p-fwd", "semantics": "hasPart"},
            {
                "type": "PointAdded",
                "point": {
                    "id": "p-fwd",
                    "content": "p",
                    "status": "live",
                    "pointKind": "statement",
                },
            },
        ]
        log_file.write_text(
            "".join(json.dumps(ev) + "\n" for ev in events),
            encoding="utf-8",
        )
        folded = fold(events)
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        got = proj.g.ro_query(
            "MATCH (n:Point {id:'p-fwd'}) RETURN n.semantics",
        ).result_set[0][0]
        assert got is None
        assert "semantics" not in folded["p-fwd"]
        assert check_consistency(str(log_file), proj)["ok"] is True
    finally:
        inst.close()


def test_r7_p2_2_cross_file_entity_mutated_and_point_revised_semantics_parity(tmp_path):
    import json

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    a_events = [
        {"type": "EntityMutated", "label": "Point", "id": "p1", "op": "revise", "state": {"semantics": "hasPart"}},
        {"type": "PointRevised", "id": "p2", "semantics": "hasPart"},
        {"type": "EntityMutated", "label": "Point", "id": "p3", "op": "revise", "state": {"semantics": None}},
        {"type": "PointRevised", "id": "p4", "semantics": None},
    ]
    b_events = [
        {"type": "PointAdded", "point": {"id": "p1", "content": "p1", "status": "live", "pointKind": "statement", "semantics": "dependsOn"}},
        {"type": "PointAdded", "point": {"id": "p2", "content": "p2", "status": "live", "pointKind": "statement", "semantics": "dependsOn"}},
        {"type": "PointAdded", "point": {"id": "p3", "content": "p3", "status": "live", "pointKind": "statement", "semantics": "dependsOn"}},
        {"type": "PointAdded", "point": {"id": "p4", "content": "p4", "status": "live", "pointKind": "statement", "semantics": "dependsOn"}},
    ]
    (log_dir / "a.jsonl").write_text("".join(json.dumps(ev) + "\n" for ev in a_events), encoding="utf-8")
    (log_dir / "b.jsonl").write_text("".join(json.dumps(ev) + "\n" for ev in b_events), encoding="utf-8")

    inst = TortoiseSDK(
        db_path=str(tmp_path / "r7p22.db"),
        namespace="ns-17125-r7p22",
        event_log_path=str(log_dir / "a.jsonl"),
    )
    try:
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        g = inst._get_proj().g
        expected = {"p1": "hasPart", "p2": "hasPart", "p3": None, "p4": None}
        for pid, exp in expected.items():
            got = g.ro_query(
                "MATCH (n:Point {id:$pid}) RETURN n.semantics", params={"pid": pid},
            ).result_set[0][0]
            assert got == exp, (pid, got, exp)
    finally:
        inst.close()


def test_r7_p2_3_consistency_catches_corrupted_list_semantics(tmp_path):
    import json

    from tortoise.consistency import check_consistency

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    events = [
        {"type": "PointAdded", "point": {"id": "pl1", "content": "pl1", "status": "live", "pointKind": "statement"}},
        {"type": "PointRevised", "id": "pl1", "semantics": ["hasPart"]},
        {"type": "PointAdded", "point": {"id": "pl2", "content": "pl2", "status": "live", "pointKind": "statement"}},
        {"type": "EntityMutated", "label": "Point", "id": "pl2", "op": "revise", "state": {"semantics": ["hasPart"]}},
    ]
    log_file.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")

    inst = TortoiseSDK(
        db_path=str(tmp_path / "r7p23.db"),
        namespace="ns-17125-r7p23",
        event_log_path=str(log_file),
    )
    try:
        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        proj = inst._get_proj()
        g = proj.g
        for pid in ("pl1", "pl2"):
            assert g.ro_query(
                "MATCH (n:Point {id:$pid}) RETURN n.semantics", params={"pid": pid},
            ).result_set == [[["hasPart"]]]
        assert check_consistency(str(log_file), proj)["ok"] is True

        g.query("MATCH (n:Point) WHERE n.id IN ['pl1', 'pl2'] SET n.semantics = 'dependsOn'")
        res = check_consistency(str(log_file), proj)
        assert res["ok"] is False
        by_id = {row["id"]: row["fields"] for row in res["divergent_points"]}
        assert "semantics" in by_id["pl1"]
        assert "semantics" in by_id["pl2"]
    finally:
        inst.close()


def test_r7_p2_4_record_projection_operator_annotated_short_aliases_and_precedence():
    from tortoise import record_projection as rp

    short_only = {"type": "OperatorAnnotated", "ts": "2026-12-25T00:00:00+00:00", "id": "op-1", "bias": 0.5}
    stmts = rp.mutations_for(short_only, org_id="org-1", graph_id="g-1")
    assert any("annotator_bias" in st.sql and 0.5 in st.params for st in stmts)

    both = {
        "type": "OperatorAnnotated",
        "ts": "2026-12-25T00:00:01+00:00",
        "id": "op-2",
        "annotator_bias": 0.9,
        "bias": 0.5,
        "semantics": "hasPart",
        "annotator_confidence": 0.8,
        "status": "retracted",
    }
    plan = rp.replay_plan([short_only, both], org_id="org-1", graph_id="g-1")
    point_stmts = [st for st in plan if not st.sql.startswith("INSERT INTO public.journal_event ")]
    assert len(point_stmts) == 2
    assert "annotator_bias" in point_stmts[0].sql and 0.5 in point_stmts[0].params
    assert "annotator_bias" in point_stmts[1].sql and 0.9 in point_stmts[1].params
    assert 0.5 not in point_stmts[1].params
    rendered_both = f"{point_stmts[1].sql} {point_stmts[1].params!r}"
    assert "semantics" not in rendered_both
    assert "annotator_confidence" not in rendered_both
    assert "retracted" not in rendered_both


def test_r7_p2_5_record_projection_point_semantics_snapshot_and_patch_parity():
    import json

    from tortoise import record_projection as rp

    bad_snapshot_values = (2**70, "x\u0000", "\ud800", ["hasPart"], None, {"a": 1})
    for ev_type in ("OperatorAdded", "PointAdded", "OperatorPromoted"):
        for idx, bad_val in enumerate(bad_snapshot_values):
            rec = {
                "type": ev_type,
                "ts": "2026-12-25T00:00:00+00:00",
                "point": {
                    "id": f"{ev_type}-{idx}",
                    "content": "c",
                    "status": "live",
                    "pointKind": "statement",
                    "semantics": bad_val,
                },
            }
            stmts = rp.mutations_for(rec, org_id="org-1", graph_id="g-1")
            point_inserts = [st for st in stmts if st.sql.startswith("INSERT INTO public.point ")]
            assert point_inserts, ev_type
            for st in point_inserts:
                props_json = json.loads(st.params[-1])
                assert "semantics" not in props_json, (ev_type, bad_val, props_json)

    valid_snap = rp.mutations_for(
        {
            "type": "OperatorAdded",
            "ts": "2026-12-25T00:00:00+00:00",
            "point": {
                "id": "op-valid",
                "content": "c",
                "status": "live",
                "pointKind": "operator",
                "semantics": "dependsOn",
            },
        },
        org_id="org-1",
        graph_id="g-1",
    )
    valid_props = json.loads(
        next(st for st in valid_snap if st.sql.startswith("INSERT INTO public.point ")).params[-1]
    )
    assert valid_props["semantics"] == "dependsOn"

    for ev_type in ("PointRevised", "EntityMutated"):
        for val, exp in ((2**70, None), ("x\u0000", None), ("hasPart", "hasPart"), (["hasPart"], ["hasPart"])):
            rec = (
                {"type": ev_type, "ts": "2026-12-25T00:00:00+00:00", "id": "p-patch", "semantics": val}
                if ev_type == "PointRevised"
                else {
                    "type": ev_type,
                    "ts": "2026-12-25T00:00:00+00:00",
                    "label": "Point",
                    "id": "p-patch",
                    "op": "revise",
                    "state": {"semantics": val},
                }
            )
            stmts = rp.mutations_for(rec, org_id="org-1", graph_id="g-1")
            upd = next(st for st in stmts if st.sql.startswith("UPDATE public.point "))
            if exp is None:
                assert "props - 'semantics'" in upd.sql or json.loads(upd.params[-4]).get("semantics") is None, (ev_type, val, upd)
            else:
                assert json.loads(upd.params[-4])["semantics"] == exp, (ev_type, val, upd)


def test_r7_p2_6_relation_candidates_respects_canonical_semantics_over_label(sdk):
    from tortoise.relation_candidates import _existing_pair_state, legal_relation_candidates

    g = sdk._get_proj().g

    a = sdk.create_entity("object", "Goal A R7P26", objectKind="core:goal", status="live")["node"]["id"]
    b = sdk.create_entity("object", "Goal B R7P26", objectKind="core:goal", status="live")["node"]["id"]
    op_id = sdk.link_entities("dependsOn", b, a)["id"]
    g.query("MATCH (op:Point {id:$oid}) SET op.label = 'serves'", params={"oid": op_id})
    assert _existing_pair_state(g, a, b) == ("coherence", False, False)
    cands = legal_relation_candidates(sdk, a, b)
    cand_preds = {c["predicate"] for c in (*cands["primary"], *cands["more"])}
    assert "dependsOn" in cand_preds

    # Malformed semantics never falls back to label="serves".
    g.query("MATCH (op:Point {id:$oid}) SET op.semantics = 42", params={"oid": op_id})
    assert _existing_pair_state(g, a, b) == ("coherence", False, False)

    # Padded canonical semantics=" serves " with custom label DOES suppress dependsOn.
    g.query("MATCH (op:Point {id:$oid}) SET op.label = 'customRel', op.semantics = ' serves '", params={"oid": op_id})
    assert _existing_pair_state(g, a, b) == ("coherence", True, False)
    cands_suppressed = legal_relation_candidates(sdk, a, b)
    suppressed_preds = {c["predicate"] for c in (*cands_suppressed["primary"], *cands_suppressed["more"])}
    assert "dependsOn" not in suppressed_preds

    # Padded neutral direction " - " neither registers mechanism nor suppresses dependsOn.
    g.query("MATCH (op:Point {id:$oid}) SET op.direction = ' - '", params={"oid": op_id})
    assert _existing_pair_state(g, a, b) == (None, False, False)

    # Legacy absent semantics with label="serves" and active direction still suppresses.
    g.query("MATCH (op:Point {id:$oid}) SET op.label = 'serves', op.semantics = NULL, op.direction = '->'", params={"oid": op_id})
    assert _existing_pair_state(g, a, b) == ("coherence", True, False)


def test_r8_p2_1_pending_reconciliation_ignores_forward_revision_before_creation(tmp_path, monkeypatch):
    import json

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r8p21.db"),
        namespace="ns-17125-r8p21",
        event_log_path=str(log_file),
    )
    try:
        for idx, rev_kind in enumerate(("PointRevised", "EntityMutated")):
            a_name = f"Goal A R8P21 {idx}"
            b_name = f"Goal B R8P21 {idx}"
            a = inst.create_entity("object", a_name, objectKind="core:goal", status="live")["node"]["id"]
            b = inst.create_entity("object", b_name, objectKind="core:goal", status="live")["node"]["id"]
            op_id = inst.link_entities("dependsOn", a, b)["id"]

            raw_lines = [
                json.loads(line)
                for line in log_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for ev in raw_lines:
                if ev.get("type") == "OperatorAdded" and (ev.get("point") or {}).get("id") == op_id:
                    ev["point"].pop("semantics", None)
            fwd_ev = (
                {"type": "PointRevised", "id": op_id, "semantics": "hasPart"}
                if rev_kind == "PointRevised"
                else {
                    "type": "EntityMutated",
                    "label": "Point",
                    "op": "revise",
                    "id": op_id,
                    "state": {"semantics": "hasPart"},
                }
            )
            log_file.write_text(
                "".join(json.dumps(ev) + "\n" for ev in [fwd_ev, *raw_lines]),
                encoding="utf-8",
            )

            inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
            row = inst._get_proj().g.ro_query(
                "MATCH (o:Point {id:$oid}) RETURN o.label, o.semantics, o.direction",
                params={"oid": op_id},
            ).result_set
            assert row == [["dependsOn", None, "<-"]], rev_kind

            assert inst._find_live_binary_operator(
                "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
            ) == op_id, (rev_kind, "cached")

            monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
            assert inst._find_live_binary_operator(
                "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
            ) == op_id, (rev_kind, "pending")
            res = apply_relation_edges(
                inst,
                [{"src": a_name, "dst": b_name, "predicate": "dependsOn"}],
                {a_name: [(a, "core:goal")], b_name: [(b, "core:goal")]},
            )
            assert res["edges"][0]["created"] is False, rev_kind
            assert res["edges"][0]["operator_id"] == op_id, rev_kind
            monkeypatch.undo()
    finally:
        inst.close()


def test_r8_p2_2_record_projection_operator_annotated_invalid_canonical_falls_back_to_alias():
    from tortoise import record_projection as rp
    from tortoise.projection import _annotator_dims

    cases = (
        ({"annotator_bias": {}, "bias": 0.5}, {"annotator_bias": 0.5}),
        ({"annotator_bias": float("nan"), "bias": 0.5}, {"annotator_bias": 0.5}),
        ({"annotator_bias": "bad\x00", "bias": 0.5}, {"annotator_bias": 0.5}),
        ({"annotator_bias": None, "bias": 0.5}, {"annotator_bias": None}),
        ({"annotator_bias": {}, "bias": {"bad": 1}}, {}),
    )
    for idx, (extra, expected) in enumerate(cases):
        ev = {
            "type": "OperatorAnnotated",
            "id": f"op-r8p22-{idx}",
            "ts": "2026-12-25T00:00:00+00:00",
            **extra,
        }
        assert _annotator_dims(ev, aliases=True) == expected, extra
        stmts = rp.mutations_for(ev, org_id="o", graph_id="g")
        upd = next(st for st in stmts if st.sql.startswith("UPDATE public.point "))
        if not expected:
            assert "SET node_key = node_key" in upd.sql, (extra, upd)
        else:
            assert "SET annotator_bias = %s" in upd.sql, (extra, upd)
            assert upd.params[0] == expected["annotator_bias"], (extra, upd)


def test_r9_p2_1_depends_on_alternate_spellings_route_to_coherence_and_classify_operator(tmp_path):
    for spelling in ("depends_on", "depends-on", "depends on", "DEPENDS_ON", "dependsOn"):
        assert TortoiseSDK._scalar_relation_creates_operator(spelling) is True, spelling
    for spelling in ("has_part", "has-part"):
        assert TortoiseSDK._scalar_relation_creates_operator(spelling) is False, spelling

    inst = TortoiseSDK(
        db_path=str(tmp_path / "r9p21.db"),
        namespace="ns-17125-r9p21",
    )
    try:
        api = inst.create_entity("object", "API R9P21", objectKind="dev:api", status="live")["node"]["id"]
        db = inst.create_entity("object", "DB R9P21", objectKind="dev:database", status="live")["node"]["id"]

        results = [
            inst.link_entities(spelling, api, db)
            for spelling in ("depends_on", "depends-on", "dependsOn")
        ]
        for spelling, res in zip(("depends_on", "depends-on", "dependsOn"), results, strict=True):
            assert res["id"], (spelling, res)
            assert res["is_operator"] is True, (spelling, res)
            assert res["op_type"] == "coherence", (spelling, res)
            assert res["direction"] == "<-", (spelling, res)
            assert res["semantics"] == "dependsOn", (spelling, res)
            assert res["label"] == "dependsOn", (spelling, res)
        assert inst._find_live_binary_operator(
            "coherence", api, db, label="dependsOn", direction=None, semantics="dependsOn",
        ) in {res["id"] for res in results}

        bare = inst._get_proj().g.ro_query(
            "MATCH ()-[r:dependsOn]->() RETURN count(r)"
        ).result_set
        assert bare == [[0]]

        with pytest.raises(ValueError):
            inst.link_entities("depends_on", api, db, operator=False)

        g1 = inst.create_entity("object", "Goal 1 R9P21", objectKind="core:goal", status="live")["node"]["id"]
        g2 = inst.create_entity("object", "Goal 2 R9P21", objectKind="core:goal", status="live")["node"]["id"]
        hp = inst.link_entities("has_part", g1, g2, operator=True)
        assert hp["is_operator"] is True, hp
        assert hp["op_type"] == "coherence", hp
        assert hp["semantics"] == "hasPart", hp
        assert hp["label"] == "hasPart", hp
    finally:
        inst.close()


def test_r9_p2_2_pending_reconciliation_normalizes_nested_point_revisions(tmp_path, monkeypatch):
    import json

    from tortoise.projection import fold

    # Case 1: trailing nested PointRevised rewrites semantics before rebuild.
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_file = log_dir / "events.jsonl"
    inst = TortoiseSDK(
        db_path=str(tmp_path / "r9p22.db"),
        namespace="ns-17125-r9p22",
        event_log_path=str(log_file),
    )
    try:
        a = inst.create_entity("object", "Goal A R9P22", objectKind="core:goal", status="live")["node"]["id"]
        b = inst.create_entity("object", "Goal B R9P22", objectKind="core:goal", status="live")["node"]["id"]
        op_id = inst.link_entities("dependsOn", a, b)["id"]

        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "PointRevised",
                "point": {"id": op_id, "semantics": "hasPart"},
            }) + "\n")

        raw_lines = [
            json.loads(line)
            for line in log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert fold(raw_lines)[op_id]["semantics"] == "hasPart"

        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None

        inst._get_proj()._rebuild_all_replay(str(log_dir), confirm_destructive=True)
        row = inst._get_proj().g.ro_query(
            "MATCH (o:Point {id:$oid}) RETURN o.semantics",
            params={"oid": op_id},
        ).result_set
        assert row == [["hasPart"]]

        monkeypatch.undo()
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None

        monkeypatch.setattr(inst, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst._find_live_binary_operator(
            "coherence", a, b, label="dependsOn", direction=None, semantics="dependsOn",
        ) is None
        monkeypatch.undo()
    finally:
        inst.close()

    # Case 2: nested forward PointRevised ahead of OperatorAdded is ignored.
    fwd_dir = tmp_path / "fwd_logs"
    fwd_dir.mkdir()
    fwd_file = fwd_dir / "events.jsonl"
    inst2 = TortoiseSDK(
        db_path=str(tmp_path / "r9p22_fwd.db"),
        namespace="ns-17125-r9p22-fwd",
        event_log_path=str(fwd_file),
    )
    try:
        a2 = inst2.create_entity("object", "Goal A R9P22 FWD", objectKind="core:goal", status="live")["node"]["id"]
        b2 = inst2.create_entity("object", "Goal B R9P22 FWD", objectKind="core:goal", status="live")["node"]["id"]
        op_id2 = inst2.link_entities("dependsOn", a2, b2)["id"]

        raw_lines2 = [
            json.loads(line)
            for line in fwd_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        for ev in raw_lines2:
            if ev.get("type") == "OperatorAdded" and (ev.get("point") or {}).get("id") == op_id2:
                ev["point"].pop("semantics", None)
        fwd_ev = {
            "type": "PointRevised",
            "point": {"id": op_id2, "semantics": "hasPart"},
        }
        fwd_file.write_text(
            "".join(json.dumps(ev) + "\n" for ev in [fwd_ev, *raw_lines2]),
            encoding="utf-8",
        )

        inst2._get_proj()._rebuild_all_replay(str(fwd_dir), confirm_destructive=True)
        row2 = inst2._get_proj().g.ro_query(
            "MATCH (o:Point {id:$oid}) RETURN o.label, o.semantics, o.direction",
            params={"oid": op_id2},
        ).result_set
        assert row2 == [["dependsOn", None, "<-"]]

        assert inst2._find_live_binary_operator(
            "coherence", a2, b2, label="dependsOn", direction=None, semantics="dependsOn",
        ) == op_id2

        monkeypatch.setattr(inst2, "_has_unprojected_jsonl_writes", lambda: True)
        assert inst2._find_live_binary_operator(
            "coherence", a2, b2, label="dependsOn", direction=None, semantics="dependsOn",
        ) == op_id2
        monkeypatch.undo()
    finally:
        inst2.close()


def test_r9_p2_3_record_projection_operator_annotated_validates_double_precision_independently():
    from tortoise import record_projection as rp

    def _upd(extra: dict):
        ev = {
            "type": "OperatorAnnotated",
            "id": "op1",
            "ts": "2026-12-25T00:00:00+00:00",
            **extra,
        }
        stmts = rp.mutations_for(ev, org_id="o", graph_id="g")
        return next(st for st in stmts if st.sql.startswith("UPDATE public.point "))

    # Exact Codex reproduction: invalid array bias must not abort or drop sibling precision.
    upd = _upd({"bias": [0.2], "precision": 0.5})
    assert "annotator_bias" not in upd.sql
    assert "[0.2]" not in repr(upd.params)
    assert "SET annotator_precision = %s WHERE" in upd.sql
    assert upd.params == (0.5, "o", "g", "op1")

    bad_values = (
        True,
        False,
        "bad",
        "0.2",
        "NaN",
        [0.2],
        {"x": 1},
        float("nan"),
        float("inf"),
        float("-inf"),
        10**400,
    )
    for bad in bad_values:
        upd_alias = _upd({"bias": bad, "precision": 0.5})
        assert "annotator_bias" not in upd_alias.sql, (bad, upd_alias)
        assert "SET annotator_precision = %s WHERE" in upd_alias.sql, (bad, upd_alias)
        assert upd_alias.params == (0.5, "o", "g", "op1"), (bad, upd_alias)

        upd_canon = _upd({"annotator_bias": bad, "annotator_precision": 0.75})
        assert "annotator_bias" not in upd_canon.sql, (bad, upd_canon)
        assert "SET annotator_precision = %s WHERE" in upd_canon.sql, (bad, upd_canon)
        assert upd_canon.params == (0.75, "o", "g", "op1"), (bad, upd_canon)

    # Canonical invalid falls back to valid alias.
    upd_fb = _upd({"annotator_bias": [0.2], "bias": 0.4})
    assert "SET annotator_bias = %s WHERE" in upd_fb.sql
    assert upd_fb.params == (0.4, "o", "g", "op1")

    # Canonical None explicitly clears and beats valid alias.
    upd_clear = _upd({"annotator_bias": None, "bias": 0.4})
    assert "SET annotator_bias = %s WHERE" in upd_clear.sql
    assert upd_clear.params == (None, "o", "g", "op1")

    # Valid int normalizes to float for double precision column.
    upd_int = _upd({"bias": 1})
    assert "SET annotator_bias = %s WHERE" in upd_int.sql
    assert upd_int.params == (1.0, "o", "g", "op1")
    assert isinstance(upd_int.params[0], float)

    # All-invalid dims produce a no-op patch.
    upd_noop = _upd({"bias": [0.2], "annotator_precision": "NaN", "consistency": True})
    assert "SET node_key = node_key" in upd_noop.sql
