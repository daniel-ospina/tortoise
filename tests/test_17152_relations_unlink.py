"""#17152 PR 1 tests for durable structural edge unlink:
- POST /v1/relations/unlink removes structural edges live and emits DirectEdgeDeleted
- rebuild_all replays create -> delete -> re-create identically to live
- Operator-mediated unlink verifies endpoints and visibility before deleting
- record_projection generates DELETE FROM public.relation SQL for DirectEdgeDeleted
- ReadVisibilityPolicy denial on either endpoint fails closed (404)
"""
from __future__ import annotations

import contextlib
import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.record_projection as rp
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.sense_making import list_sense_making_goals


class _DenySetPolicy:
    def __init__(self, denied: set[str]):
        self._denied = set(denied)
        self.allowed_ids = None

    def allows_node(self, entity_id: str) -> bool:
        return entity_id not in self._denied


def _setup_client(tmp_path, monkeypatch, *, namespace: str = "test_17152_unlink", role: str = "owner"):
    db_file = str(tmp_path / f"{namespace}.db")
    events_dir = tmp_path / f"{namespace}_events"
    events_dir.mkdir(exist_ok=True)
    log_path = str(events_dir / "events.jsonl")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_file)
    monkeypatch.setenv("TORTOISE_DASHBOARD_URL", "https://dash.example.com")

    orig_init = TortoiseSDK.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["db_path"] = db_file
        if not kwargs.get("event_log_path"):
            kwargs["event_log_path"] = log_path
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop)
    monkeypatch.setattr(ha, "_async_audit", _noop)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    org = {
        "org_id": namespace,
        "key_id": f"k-{namespace}",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": namespace,
        "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000001716",
        "max_users": 25,
        "max_graphs": 10,
        "max_points": 50000,
        "max_api_keys": 5,
        "max_sessions": None,
        "membership_role": role,
    }

    async def _override_org():
        return dict(org)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    return TestClient(app), db_file, str(events_dir), log_path


def _teardown_client():
    app.dependency_overrides.pop(get_current_org_session_ungated, None)
    for ns in list(ha._FALLBACK_KEEPALIVE):
        anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
        if anchor is not None:
            with contextlib.suppress(Exception):
                anchor.close()


def test_unlink_structural_live_rebuild_and_relink(tmp_path, monkeypatch):
    client, db_file, events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_unlink_rt")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_rt", event_log_path=log_path)
    try:
        goal_a = sdk.create_entity("object", "Ship Core v1", objectKind="core:goal")["node"]["id"]
        owner_1 = sdk.create_entity("subject", "Maya Chen", subjectKind="naturalPerson")["node"]["id"]
        owner_2 = sdk.create_entity("subject", "Leo Kim", subjectKind="naturalPerson")["node"]["id"]
        sdk.link_entities("ownedBy", goal_a, owner_1)
        sdk.link_entities("ownedBy", goal_a, owner_2)
    finally:
        sdk.close()

    try:
        # Remove owner_1 via HTTP POST /v1/relations/unlink
        r_del = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["unlinked"] is True
        assert r_del.json()["removed_count"] == 1

        # Second unlink is idempotent (removed_count=0, unlinked=False)
        r_dup = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["unlinked"] is False
        assert r_dup.json()["removed_count"] == 0

        # Non-structural predicate without operator_id returns 422
        r_bad = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_2, "predicate": "IMPL"},
        )
        assert r_bad.status_code == 422

        # Re-link owner_1, then remove owner_2 so rebuild verifies create -> delete -> re-create order
        r_relink = client.post(
            "/v1/relations/link",
            json={"from_id": goal_a, "to_id": owner_1, "predicate": "ownedBy"},
        )
        assert r_relink.status_code == 200, r_relink.text

        r_del2 = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_2, "predicate": "ownedBy"},
        )
        assert r_del2.status_code == 200 and r_del2.json()["unlinked"] is True
        with open(log_path, encoding="utf-8") as fh:
            journal_text = fh.read()
        assert '"DirectEdgeDeleted"' in journal_text
    finally:
        _teardown_client()

    # Check live AND rebuild_all match exactly: only owner_1 owns goal_a
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_rt", event_log_path=log_path)
    try:
        live_owners = {
            o["id"]
            for g in list_sense_making_goals(sdk)["goals"]
            if g["id"] == goal_a
            for o in g["owners"]
        }
        assert live_owners == {owner_1}

        sdk._get_proj().rebuild_all(events_dir, confirm_destructive=True)
        rebuilt_owners = {
            o["id"]
            for g in list_sense_making_goals(sdk)["goals"]
            if g["id"] == goal_a
            for o in g["owners"]
        }
        assert rebuilt_owners == {owner_1}
    finally:
        sdk.close()


def test_unlink_operator_and_visibility_denied(tmp_path, monkeypatch):
    client, db_file, _events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_unlink_op")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_op", event_log_path=log_path)
    try:
        goal_a = sdk.create_entity("object", "Goal A", objectKind="core:goal")["node"]["id"]
        owner_a = sdk.create_entity("subject", "Owner A", subjectKind="naturalPerson")["node"]["id"]
        other = sdk.create_entity("subject", "Owner B", subjectKind="naturalPerson")["node"]["id"]
        op = sdk.link_entities("supports", goal_a, owner_a, operator=True, label="ownedBy")
        op_id = op["id"]
    finally:
        sdk.close()

    try:
        # Wrong endpoint pair for operator fails closed (404)
        r_wrong = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": other, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_wrong.status_code == 404

        # Wrong predicate on an ownedBy operator fails closed (404) and leaves operator intact
        r_bad_pred = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_a, "predicate": "reportsTo", "operator_id": op_id},
        )
        assert r_bad_pred.status_code == 404

        # Reversed direction on a one-way -> operator fails closed (404)
        r_bad_dir = client.post(
            "/v1/relations/unlink",
            json={"from_id": owner_a, "to_id": goal_a, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_bad_dir.status_code == 404

        # Valid operator unlink succeeds
        r_ok = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_a, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["unlinked"] is True

        # Visibility denial on endpoint blocks unlink (404)
        import tortoise.sense_making_routes as smr

        monkeypatch.setattr(smr, "_resolve_read_visibility", lambda _org: _DenySetPolicy({owner_a}))
        r_vis = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_a, "to_id": owner_a, "predicate": "ownedBy"},
        )
        assert r_vis.status_code == 404
    finally:
        _teardown_client()


def test_unlink_uses_alias_cross_label_replay_and_durability_gate(tmp_path, monkeypatch):
    import json

    import pytest

    client, db_file, _events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_unlink_edge")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_unlink_edge", event_log_path=log_path)
    try:
        goal = sdk.create_entity("object", "Target Obj", objectKind="core:goal")["node"]["id"]
        src = sdk.create_entity("subject", "Svc", subjectKind="naturalPerson")["node"]["id"]
        sdk._get_proj().g.query(
            "MATCH (a:Subject {id:$s}), (b:Object {id:$t}) MERGE (a)-[:access]->(b)",
            params={"s": src, "t": goal},
        )
        # Explain probe on _delete_structural_edge lookup uses indexed ID/property lookups, zero label scans
        seen_queries: list[tuple[str, dict]] = []
        raw_g = sdk._get_proj().g

        class _ExplainWrap:
            def ro_query(self, q, params=None):
                seen_queries.append((str(q), dict(params or {})))
                return raw_g.ro_query(q, params=params)

            def __getattr__(self, name):
                return getattr(raw_g, name)

        sdk._get_proj().g = _ExplainWrap()
        # Unavailable journal on a journaled SDK MUST fail closed without deleting live edge
        orig_get_log = sdk._get_event_log
        monkeypatch.setattr(sdk, "_get_event_log", lambda: None)
        with pytest.raises(RuntimeError, match="DirectEdgeDeleted"):
            sdk._delete_structural_edge(src, goal, "access", src_label="Subject", tgt_label="Object")
        monkeypatch.setattr(sdk, "_get_event_log", orig_get_log)
        sdk._get_proj().g = raw_g
        still_there = raw_g.ro_query(
            "MATCH (:Subject {id:$s})-[r:access]->(:Object {id:$t}) RETURN count(r)",
            params={"s": src, "t": goal},
        ).result_set[0][0]
        assert still_there == 1
        checked_seek = False
        for q, qp in seen_queries:
            if "RETURN ID(n)" in q or "RETURN count(r)" in q:
                plan_lines = raw_g.explain(q, params=qp)
                plan = "\n".join(str(r) for r in plan_lines)
                assert plan.strip(), f"Empty explain plan for: {q}"
                assert "Node By Label Scan" not in plan, f"Label scan in: {q}\n{plan}"
                assert "All Node Scan" not in plan, f"All-node scan in: {q}\n{plan}"
                if "ID(a) = $aid AND ID(b) = $bid" in q:
                    assert "NodeByIdSeek" in plan, f"Missing NodeByIdSeek in: {q}\n{plan}"
                    checked_seek = True
                else:
                    assert "Index" in plan or "NodeByIdSeek" in plan, f"Missing seek in: {q}\n{plan}"
        assert checked_seek, "Expected ID-equality edge existence query to be explained"
    finally:
        sdk.close()

    try:
        # Unlink existing access edge using legacy alias "uses"
        r_uses = client.post(
            "/v1/relations/unlink",
            json={"from_id": src, "to_id": goal, "predicate": "uses"},
        )
        assert r_uses.status_code == 200, r_uses.text
        assert r_uses.json()["unlinked"] is True
        assert r_uses.json()["predicate"] == "access"
    finally:
        _teardown_client()

    # Cross-label replay collision: Object(X)->ownedBy->Subject(Y), deleted, then Subject(X) added later
    col_dir = tmp_path / "test_17152_col_events"
    col_dir.mkdir()
    col_log = col_dir / "events.jsonl"
    col_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "e1", "id": "shared_x", "name": "Obj X", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "e2", "id": "subj_y", "name": "Subj Y", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "e3", "src": "shared_x", "tgt": "subj_y", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:04Z", "event_id": "e4", "src": "shared_x", "tgt": "subj_y", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:05Z", "event_id": "e5", "id": "shared_x", "name": "Subj X", "subjectKind": "naturalPerson"},
    ]
    col_log.write_text("\n".join(json.dumps(e) for e in col_events) + "\n", encoding="utf-8")
    col_sdk = TortoiseSDK(db_path=str(tmp_path / "col.db"), namespace="test_17152_col", event_log_path=str(col_log))
    try:
        col_sdk._get_proj().rebuild_all(str(col_dir), confirm_destructive=True)
        edge_cnt = col_sdk._get_proj().g.ro_query(
            "MATCH ()-[r:ownedBy]->() RETURN count(r)"
        ).result_set[0][0]
        assert edge_cnt == 0
    finally:
        col_sdk.close()


def test_direct_edge_deleted_record_projection_sql():
    rec = {
        "type": "DirectEdgeDeleted",
        "ts": "2026-12-26T18:00:00Z",
        "id": "g1->s1:ownedBy",
        "src": "g1",
        "tgt": "s1",
        "source_label": "Object",
        "target_label": "Subject",
        "edge_type": "ownedBy",
    }
    stmts = rp.mutations_for(rec, org_id="org_test", graph_id="g_test")
    assert len(stmts) == 1
    assert "DELETE FROM public.relation" in stmts[0].sql
    assert "ownedBy" in stmts[0].params
    assert "Object" in stmts[0].params
    assert "Subject" in stmts[0].params

    # Legacy alias "uses" canonicalizes to "access" in BOTH create and delete SQL
    rec_created_uses = {
        "type": "DirectEdgeCreated",
        "ts": "2026-12-26T17:59:00Z",
        "id": "g1->s1:uses",
        "src": "g1",
        "tgt": "s1",
        "source_label": "Object",
        "target_label": "Subject",
        "edge_type": "uses",
    }
    stmts_c = rp.mutations_for(rec_created_uses, org_id="org_test", graph_id="g_test")
    assert len(stmts_c) == 1
    assert "access" in stmts_c[0].params
    assert "uses" not in stmts_c[0].params

    rec_uses = {**rec, "edge_type": "uses"}
    stmts_uses = rp.mutations_for(rec_uses, org_id="org_test", graph_id="g_test")
    assert len(stmts_uses) == 1
    assert "access" in stmts_uses[0].params
    assert "uses" not in stmts_uses[0].params


def test_same_label_alias_collision_and_operator_semantics_precedence(tmp_path, monkeypatch):
    import json

    client, db_file, _events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_r2_sec")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_r2_sec", event_log_path=log_path)
    try:
        goal_x = sdk.create_entity("object", "Goal X", objectKind="core:goal")["node"]["id"]
        subj_a = sdk.create_entity("subject", "Subject A", subjectKind="naturalPerson")["node"]["id"]
        subj_b = sdk.create_entity("subject", "Subject B", subjectKind="naturalPerson", url=subj_a)["node"]["id"]
        sdk.link_entities("ownedBy", goal_x, subj_a)
        sdk.link_entities("ownedBy", goal_x, subj_b)

        # Unlabeled operator with explicit semantics='ownedBy' and op_type='IMPL'
        op_id = "op_sem_owned_17152"
        sdk._get_proj().g.query(
            "MATCH (g:Object {id:$g}), (s:Subject {id:$s}) "
            "CREATE (op:Point {id:$op, is_operator:true, op_type:'IMPL', semantics:'ownedBy', direction:'->'}) "
            "CREATE (g)-[:INPUT {idx:0}]->(op)-[:IMPL {idx:1, direction:'->'}]->(s)",
            params={"g": goal_x, "s": subj_a, "op": op_id},
        )
    finally:
        sdk.close()

    try:
        # P1 #1: Unlinking X->A must remove ONLY X->A and preserve X->B (even though B.url == A.id)
        r_a = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_x, "to_id": subj_a, "predicate": "ownedBy"},
        )
        assert r_a.status_code == 200, r_a.text
        assert r_a.json()["removed_count"] == 1

        # P1 #2: Predicate 'IMPL' must NOT delete an unlabeled operator whose explicit semantics='ownedBy'
        r_wrong_op = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_x, "to_id": subj_a, "predicate": "IMPL", "operator_id": op_id},
        )
        assert r_wrong_op.status_code == 404, r_wrong_op.text

        # Matching explicit semantics='ownedBy' deletes the operator
        r_ok_op = client.post(
            "/v1/relations/unlink",
            json={"from_id": goal_x, "to_id": subj_a, "predicate": "ownedBy", "operator_id": op_id},
        )
        assert r_ok_op.status_code == 200, r_ok_op.text
        assert r_ok_op.json()["removed_count"] == 1
    finally:
        _teardown_client()

    sdk_chk = TortoiseSDK(db_path=db_file, namespace="test_17152_r2_sec", event_log_path=log_path)
    try:
        rem_a = sdk_chk._get_proj().g.ro_query(
            "MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$a}) RETURN count(r)",
            params={"g": goal_x, "a": subj_a},
        ).result_set[0][0]
        rem_b = sdk_chk._get_proj().g.ro_query(
            "MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$b}) RETURN count(r)",
            params={"g": goal_x, "b": subj_b},
        ).result_set[0][0]
        assert rem_a == 0
        assert rem_b == 1
    finally:
        sdk_chk.close()

    # Same-label alias collision on DirectEdgeDeleted replay preserves X->B
    re_dir = tmp_path / "test_17152_r2_alias_replay"
    re_dir.mkdir()
    re_log = re_dir / "events.jsonl"
    re_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "r1", "id": "gx", "name": "GX", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "r2", "id": "sa", "name": "SA", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "r3", "id": "sb", "name": "SB", "subjectKind": "naturalPerson", "url": "sa"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "r4", "src": "gx", "tgt": "sa", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "r5", "src": "gx", "tgt": "sb", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:06Z", "event_id": "r6", "src": "gx", "tgt": "sa", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
    ]
    re_log.write_text("\n".join(json.dumps(e) for e in re_events) + "\n", encoding="utf-8")
    re_sdk = TortoiseSDK(db_path=str(tmp_path / "re.db"), namespace="test_17152_r2_re", event_log_path=str(re_log))
    try:
        re_sdk._get_proj().rebuild_all(str(re_dir), confirm_destructive=True)
        g = re_sdk._get_proj().g
        assert g.ro_query("MATCH (:Object {id:'gx'})-[r:ownedBy]->(:Subject {id:'sa'}) RETURN count(r)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Object {id:'gx'})-[r:ownedBy]->(:Subject {id:'sb'}) RETURN count(r)").result_set[0][0] == 1
    finally:
        re_sdk.close()


def test_ambiguous_alias_http_409_and_explicit_gid_mismatch(tmp_path, monkeypatch):
    import json
    from pathlib import Path

    client, db_file, _events_dir, log_path = _setup_client(tmp_path, monkeypatch, namespace="test_17152_r3_ambig")
    sdk = TortoiseSDK(db_path=db_file, namespace="test_17152_r3_ambig", event_log_path=log_path)
    try:
        gx = sdk.create_entity("object", "Goal X", objectKind="core:goal")["node"]["id"]
        # P1 #1: Two subjects sharing the exact same url alias
        sd = sdk.create_entity("subject", "Subj D", subjectKind="naturalPerson", url="shared_alias_17152")["node"]["id"]
        se = sdk.create_entity("subject", "Subj E", subjectKind="naturalPerson", url="shared_alias_17152")["node"]["id"]
        sdk.link_entities("ownedBy", gx, sd)
        sdk.link_entities("ownedBy", gx, se)

        # P2 #1: Canonical id A colliding with B.url == A
        sa = sdk.create_entity("subject", "Subj A", subjectKind="naturalPerson")["node"]["id"]
        sb = sdk.create_entity("subject", "Subj B", subjectKind="naturalPerson", url=sa)["node"]["id"]
        sdk.link_entities("ownedBy", gx, sa)
        sdk.link_entities("ownedBy", gx, sb)
        gid_b = int(
            sdk._get_proj().g.ro_query("MATCH (s:Subject {id:$id}) RETURN ID(s)", params={"id": sb}).result_set[0][0]
        )

        # Unique alias unlink emits canonical id matching rebuild_all
        sc = sdk.create_entity("subject", "Subj C", subjectKind="naturalPerson", url="unique_alias_17152")["node"]["id"]
        sdk.link_entities("ownedBy", gx, sc)
        log_file = Path(log_path)
        before_del = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        before_del_cnt = sum(1 for ev in before_del if ev.get("type") == "DirectEdgeDeleted")

        # Explicit gid pointing at alias-only B must be refused (return 0, zero journal writes, both edges intact)
        assert sdk._delete_structural_edge(gx, sa, "ownedBy", src_label="Object", tgt_label="Subject", tgt_gid=gid_b) == 0
        after_gid = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert sum(1 for ev in after_gid if ev.get("type") == "DirectEdgeDeleted") == before_del_cnt
        g = sdk._get_proj().g
        assert g.ro_query("MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$s}) RETURN count(r)", params={"g": gx, "s": sa}).result_set[0][0] == 1
        assert g.ro_query("MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$s}) RETURN count(r)", params={"g": gx, "s": sb}).result_set[0][0] == 1

        # Unique alias unlink emits canonical C id
        assert sdk._delete_structural_edge(gx, "unique_alias_17152", "ownedBy", src_label="Object", tgt_label="Subject") == 1
        after_c = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        del_evs = [ev for ev in after_c if ev.get("type") == "DirectEdgeDeleted"]
        assert len(del_evs) == before_del_cnt + 1
        assert del_evs[-1]["tgt"] == sc
    finally:
        sdk.close()

    try:
        log_file = Path(log_path)
        before_http = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        before_http_cnt = sum(1 for ev in before_http if ev.get("type") == "DirectEdgeDeleted")
        r_ambig = client.post(
            "/v1/relations/unlink",
            json={"from_id": gx, "to_id": "shared_alias_17152", "predicate": "ownedBy"},
        )
        assert r_ambig.status_code == 409, r_ambig.text
        after_http = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert sum(1 for ev in after_http if ev.get("type") == "DirectEdgeDeleted") == before_http_cnt
    finally:
        _teardown_client()

    chk = TortoiseSDK(db_path=db_file, namespace="test_17152_r3_ambig", event_log_path=log_path)
    try:
        g = chk._get_proj().g
        assert g.ro_query("MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$s}) RETURN count(r)", params={"g": gx, "s": sd}).result_set[0][0] == 1
        assert g.ro_query("MATCH (:Object {id:$g})-[r:ownedBy]->(:Subject {id:$s}) RETURN count(r)", params={"g": gx, "s": se}).result_set[0][0] == 1
    finally:
        chk.close()
