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


def test_replay_forged_tests_label_records_mismatch_while_non_tests_stays_strict(tmp_path):
    import json

    # Case 1: non-tests DirectEdgeCreated with pinned source_label="Object" does NOT fall
    # back to an unrelated :Subject sharing the same id.
    strict_dir = tmp_path / "test_17152_r7_strict"
    strict_dir.mkdir()
    strict_log = strict_dir / "events.jsonl"
    strict_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "s1", "id": "absent_obj_17152", "name": "Collision Subject", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "s2", "id": "target_subj_17152", "name": "Target Subject", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "s3", "src": "absent_obj_17152", "tgt": "target_subj_17152", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
    ]
    strict_log.write_text("\n".join(json.dumps(e) for e in strict_events) + "\n", encoding="utf-8")
    strict_sdk = TortoiseSDK(db_path=str(tmp_path / "strict.db"), namespace="test_17152_r7_strict", event_log_path=str(strict_log))
    try:
        strict_sdk._get_proj().rebuild_all(str(strict_dir), confirm_destructive=True)
        g = strict_sdk._get_proj().g
        assert g.ro_query(
            "MATCH (:Subject {id:'absent_obj_17152'})-[r:ownedBy]->(:Subject {id:'target_subj_17152'}) RETURN count(r)"
        ).result_set[0][0] == 0
    finally:
        strict_sdk.close()

    # Case 2: forged source_label="Object" on `tests` still resolves the actual :Point
    # layer so enforce_kind_pair records the mismatch and valid_test_target_shape omits it.
    tests_dir = tmp_path / "test_17152_r7_tests"
    tests_dir.mkdir()
    tests_log = tests_dir / "events.jsonl"
    tests_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "p1", "id": "pt_src_17152", "point": {"id": "pt_src_17152", "content": "Src stmt", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "p2", "id": "pt_tgt_17152", "point": {"id": "pt_tgt_17152", "content": "Tgt stmt", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "p3", "src": "pt_src_17152", "tgt": "pt_tgt_17152", "source_label": "Object", "target_label": "Point", "edge_type": "tests"},
    ]
    tests_log.write_text("\n".join(json.dumps(e) for e in tests_events) + "\n", encoding="utf-8")
    tests_sdk = TortoiseSDK(db_path=str(tmp_path / "tests.db"), namespace="test_17152_r7_tests", event_log_path=str(tests_log))
    try:
        proj = tests_sdk._get_proj()
        proj._kind_pair_replay_stats.clear()
        proj._kind_pair_replay_mismatches.clear()
        proj.rebuild_all(str(tests_dir), confirm_destructive=True)
        assert proj._kind_pair_replay_stats.get("mismatch", 0) == 1
        diagnostics = [
            (m["from_kind"].split(":")[-1], m["to_kind"].split(":")[-1])
            for m in proj._kind_pair_replay_mismatches
            if m["predicate"] == "tests" and m["surface"] == "DirectEdgeCreated.replay"
        ]
        assert diagnostics == [("statement", "statement")]
        assert proj.g.ro_query(
            "MATCH (:Point {id:'pt_src_17152'})-[r:tests]->(:Point {id:'pt_tgt_17152'}) RETURN count(r)"
        ).result_set[0][0] == 0
    finally:
        tests_sdk.close()


def test_jsonl_truth_readers_respect_direct_edge_deleted(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "test_17152_r7_truth.jsonl"
    base_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "e1", "id": "g1", "name": "Goal 1", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "e1b", "id": "g1", "name": "Subj G1", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "e2", "id": "p1", "name": "Person 1", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:03Z", "event_id": "e3", "id": "o1", "name": "Obj 1", "objectKind": "core:WorkItem"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:04Z", "event_id": "e4", "id": "s1", "name": "Subj 1", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "e5", "src": "g1", "tgt": "p1", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:06Z", "event_id": "e6", "src": "g1", "tgt": "p1", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy", "idx": 1},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:07Z", "event_id": "e7", "src": "o1", "tgt": "s1", "source_label": "Object", "target_label": "Subject", "edge_type": "uses", "idx": 0},
    ]
    log_file.write_text("\n".join(json.dumps(e) for e in base_events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "truth.db"), namespace="test_17152_r7_truth", event_log_path=str(log_file))
    try:
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert sdk._has_edge_in_record("g1", "p1", "ownedBy") is True
        assert sdk._has_edge_in_record("o1", "s1", "uses") is True
        assert sdk._has_edge_in_record("o1", "s1", "access") is True
        assert sdk._owned_by_path_jsonl(["g1"], {"p1"}, max_hops=4) is True
        before_edges = sdk._journal_truth_snapshot()["edges"]
        before_keys = {(e["rel"], e["src"], e["tgt"], e["src_label"], e["idx"]) for e in before_edges}
        assert ("ownedBy", "g1", "p1", "Object", 0) in before_keys
        assert ("ownedBy", "g1", "p1", "Subject", 1) in before_keys
        assert ("uses", "o1", "s1", "Object", 0) in before_keys

        del_events = [
            {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:08Z", "event_id": "e8", "src": "g1", "tgt": "p1", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
            {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:09Z", "event_id": "e9", "src": "o1", "tgt": "s1", "source_label": "Object", "target_label": "Subject", "edge_type": "access"},
        ]
        with log_file.open("a", encoding="utf-8") as fh:
            for ev in del_events:
                fh.write(json.dumps(ev) + "\n")

        # P2-1: deleting Object(g1)->Subject(p1) must preserve Subject(g1)->Subject(p1)
        # across _has_edge_in_record, _owned_by_path_jsonl, and _journal_truth_snapshot.
        assert sdk._has_edge_in_record("g1", "p1", "ownedBy") is True
        assert sdk._has_edge_in_record("o1", "s1", "uses") is False
        assert sdk._has_edge_in_record("o1", "s1", "access") is False
        assert sdk._owned_by_path_jsonl(["g1"], {"p1"}, max_hops=4) is True
        after_edges = sdk._journal_truth_snapshot()["edges"]
        after_keys = {(e["rel"], e["src"], e["tgt"], e["src_label"], e["idx"]) for e in after_edges}
        assert ("ownedBy", "g1", "p1", "Object", 0) not in after_keys
        assert ("ownedBy", "g1", "p1", "Subject", 1) in after_keys
        assert ("uses", "o1", "s1", "Object", 0) not in after_keys

        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:10Z", "event_id": "e10",
                "src": "g1", "tgt": "p1", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy",
            }) + "\n")
        assert sdk._has_edge_in_record("g1", "p1", "ownedBy") is False
        assert sdk._owned_by_path_jsonl(["g1"], {"p1"}, max_hops=4) is False
    finally:
        sdk.close()


def test_17152_r2_truth_store_and_tests_collision_parity(tmp_path, monkeypatch):
    import contextlib
    import json

    # 1. P2-1: Subject(x) and Object(x) both owning Subject(y) at idx=0 in BOTH creation orders.
    for order_name, first_lbl, second_lbl in (
        ("subj_first", "Subject", "Object"),
        ("obj_first", "Object", "Subject"),
    ):
        case_dir = tmp_path / f"test_17152_r2_{order_name}"
        case_dir.mkdir()
        log_file = case_dir / "events.jsonl"
        events = [
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "e1", "id": "x_id", "name": "Subj X", "subjectKind": "naturalPerson"},
            {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "e2", "id": "x_id", "name": "Obj X", "objectKind": "core:goal"},
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "e3", "id": "y_id", "name": "Subj Y", "subjectKind": "naturalPerson"},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "e4", "src": "x_id", "tgt": "y_id", "source_label": first_lbl, "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "e5", "src": "x_id", "tgt": "y_id", "source_label": second_lbl, "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
            {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:06Z", "event_id": "e6", "src": "x_id", "tgt": "y_id", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        ]
        log_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        sdk = TortoiseSDK(db_path=str(tmp_path / f"{order_name}.db"), namespace=f"test_17152_r2_{order_name}", event_log_path=str(log_file))
        try:
            monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
            snap_edges = {(e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"], e["idx"]) for e in sdk._journal_truth_snapshot()["edges"]}
            assert ("ownedBy", "x_id", "y_id", "Subject", "Subject", 0) in snap_edges
            assert ("ownedBy", "x_id", "y_id", "Object", "Subject", 0) not in snap_edges
            assert sdk._has_edge_in_record("x_id", "y_id", "ownedBy") is True
            assert sdk._owned_by_path_jsonl(["x_id"], {"y_id"}, max_hops=4) is True

            sdk._get_proj().rebuild_all(str(case_dir), confirm_destructive=True)
            g = sdk._get_proj().g
            assert g.ro_query("MATCH (:Subject {id:'x_id'})-[r:ownedBy]->(:Subject {id:'y_id'}) RETURN count(r)").result_set[0][0] == 1
            assert g.ro_query("MATCH (:Object {id:'x_id'})-[r:ownedBy]->(:Subject {id:'y_id'}) RETURN count(r)").result_set[0][0] == 0

            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:07Z", "event_id": "e7",
                    "src": "x_id", "tgt": "y_id", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy",
                }) + "\n")
            assert sdk._has_edge_in_record("x_id", "y_id", "ownedBy") is False
            assert sdk._owned_by_path_jsonl(["x_id"], {"y_id"}, max_hops=4) is False
        finally:
            sdk.close()

    # 2. P2-2: unlabeled delete on ambiguous source preserves both edges; src_label + URL alias canonicalizes.
    ambig_dir = tmp_path / "test_17152_r2_ambig_untyped"
    ambig_dir.mkdir()
    ambig_log = ambig_dir / "events.jsonl"
    ambig_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "a1", "id": "ax", "name": "Subj AX", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "a2", "id": "ax", "name": "Obj AX", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "a3", "id": "ay", "name": "Subj AY", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "a4", "src": "ax", "tgt": "ay", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "a5", "src": "ax", "tgt": "ay", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
        {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:06Z", "event_id": "a6", "src": "ax", "tgt": "ay", "edge_type": "ownedBy"},
        # Alias canonicalization: create via src_label + URL alias, delete via canonical id.
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:07Z", "event_id": "a7", "id": "sx_alias", "url": "https://example.com/sx_17152", "name": "Alias X", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:08Z", "event_id": "a8", "id": "sy_alias", "name": "Alias Y", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:09Z", "event_id": "a9", "src": "https://example.com/sx_17152", "tgt": "sy_alias", "src_label": "Subject", "tgt_label": "Subject", "edge_type": "ownedBy", "idx": 0},
        {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:10Z", "event_id": "a10", "src": "sx_alias", "tgt": "sy_alias", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
    ]
    ambig_log.write_text("\n".join(json.dumps(e) for e in ambig_events) + "\n", encoding="utf-8")
    ambig_sdk = TortoiseSDK(db_path=str(tmp_path / "ambig_untyped.db"), namespace="test_17152_r2_ambig_untyped", event_log_path=str(ambig_log))
    try:
        monkeypatch.setattr(ambig_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap_edges = {(e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"]) for e in ambig_sdk._journal_truth_snapshot()["edges"]}
        assert ("ownedBy", "ax", "ay", "Subject", "Subject") in snap_edges
        assert ("ownedBy", "ax", "ay", "Object", "Subject") in snap_edges
        assert ("ownedBy", "sx_alias", "sy_alias", "Subject", "Subject") not in snap_edges
        assert ambig_sdk._has_edge_in_record("sx_alias", "sy_alias", "ownedBy") is False

        ambig_sdk._get_proj().rebuild_all(str(ambig_dir), confirm_destructive=True)
        g = ambig_sdk._get_proj().g
        assert g.ro_query("MATCH (:Subject {id:'ax'})-[r:ownedBy]->(:Subject {id:'ay'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Object {id:'ax'})-[r:ownedBy]->(:Subject {id:'ay'}) RETURN count(r)").result_set[0][0] == 1
    finally:
        ambig_sdk.close()

    # 3. P2-3: tests record pinning absent Event(col_17152)->Point must NOT materialize onto Object(col_17152).
    col_dir = tmp_path / "test_17152_r2_tests_col"
    col_dir.mkdir()
    col_log = col_dir / "events.jsonl"
    col_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "c1", "id": "col_17152", "name": "Unrelated Obj", "objectKind": "core:WorkItem"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "c2", "id": "pt_col_17152", "point": {"id": "pt_col_17152", "content": "Claim", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "c3", "src": "col_17152", "tgt": "pt_col_17152", "source_label": "Event", "target_label": "Point", "edge_type": "tests"},
    ]
    col_log.write_text("\n".join(json.dumps(e) for e in col_events) + "\n", encoding="utf-8")
    col_sdk = TortoiseSDK(db_path=str(tmp_path / "tests_col.db"), namespace="test_17152_r2_tests_col", event_log_path=str(col_log))
    try:
        col_sdk._get_proj().rebuild_all(str(col_dir), confirm_destructive=True)
        assert col_sdk._get_proj().g.ro_query(
            "MATCH (:Object {id:'col_17152'})-[r:tests]->(:Point {id:'pt_col_17152'}) RETURN count(r)"
        ).result_set[0][0] == 0
    finally:
        col_sdk.close()

    # 4. P2-4: unsupported DirectEdgeDeleted(IMPL) is ignored across snapshot, _has_edge_in_record, and rebuild.
    impl_dir = tmp_path / "test_17152_r2_impl_allowlist"
    impl_dir.mkdir()
    impl_log = impl_dir / "events.jsonl"
    impl_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "i1", "id": "pa_17152", "point": {"id": "pa_17152", "content": "A", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "i2", "id": "pb_17152", "point": {"id": "pb_17152", "content": "B", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "i3", "src": "pa_17152", "tgt": "pb_17152", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:04Z", "event_id": "i4", "src": "pa_17152", "tgt": "pb_17152", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
    ]
    impl_log.write_text("\n".join(json.dumps(e) for e in impl_events) + "\n", encoding="utf-8")
    impl_sdk = TortoiseSDK(db_path=str(tmp_path / "impl_allow.db"), namespace="test_17152_r2_impl_allowlist", event_log_path=str(impl_log))
    try:
        monkeypatch.setattr(impl_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert impl_sdk._has_edge_in_record("pa_17152", "pb_17152", "IMPL") is True
        assert any(
            e["rel"] == "IMPL" and e["src"] == "pa_17152" and e["tgt"] == "pb_17152"
            for e in impl_sdk._journal_truth_snapshot()["edges"]
        )
        impl_sdk._get_proj().rebuild_all(str(impl_dir), confirm_destructive=True)
        assert impl_sdk._get_proj().g.ro_query(
            "MATCH (:Point {id:'pa_17152'})-[r:IMPL]->(:Point {id:'pb_17152'}) RETURN count(r)"
        ).result_set[0][0] == 1
    finally:
        impl_sdk.close()

    # 5. Coverage gap 1: PG _has_edge_in_record(..., "uses") binds "access" in SQL params.
    captured: dict[str, object] = {}

    class _FakeCursor:
        def execute(self, sql, params):
            captured["sql"] = sql
            captured["params"] = params

        def fetchone(self):
            return (1,)

    @contextlib.contextmanager
    def _fake_scoped_pg(_org_id):
        yield object(), _FakeCursor()

    pg_sdk = TortoiseSDK(db_path=str(tmp_path / "pg_fake.db"), namespace="test_17152_r2_pg_fake", event_log_path=str(impl_log))
    try:
        monkeypatch.setattr(pg_sdk, "_pg_record_scope", lambda: ("org_17152", "graph_17152"))
        monkeypatch.setattr(pg_sdk, "_scoped_pg_record", _fake_scoped_pg)
        assert pg_sdk._has_edge_in_record("o1", "s1", "uses") is True
        assert captured["params"] == ("org_17152", "graph_17152", "access", "o1", "s1")
    finally:
        pg_sdk.close()

    # 6. Coverage gap 2: target_label-only deletion preserves sibling target label in BOTH insertion orders at idx=0.
    for order_name, first_tgt_lbl, second_tgt_lbl in (
        ("subj_first", "Subject", "Object"),
        ("obj_first", "Object", "Subject"),
    ):
        tgt_dir = tmp_path / f"test_17152_r2_tgt_label_{order_name}"
        tgt_dir.mkdir()
        tgt_log = tgt_dir / "events.jsonl"
        tgt_events = [
            {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "t1", "id": "a_tgt", "name": "Goal A", "objectKind": "core:goal"},
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "t2", "id": "b_tgt", "name": "Subj B", "subjectKind": "naturalPerson"},
            {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:03Z", "event_id": "t3", "id": "b_tgt", "name": "Obj B", "objectKind": "core:Team"},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "t4", "src": "a_tgt", "tgt": "b_tgt", "source_label": "Object", "target_label": first_tgt_lbl, "edge_type": "ownedBy", "idx": 0},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "t5", "src": "a_tgt", "tgt": "b_tgt", "source_label": "Object", "target_label": second_tgt_lbl, "edge_type": "ownedBy", "idx": 0},
        ]
        tgt_log.write_text("\n".join(json.dumps(e) for e in tgt_events) + "\n", encoding="utf-8")
        tgt_sdk = TortoiseSDK(db_path=str(tmp_path / f"tgt_label_{order_name}.db"), namespace=f"test_17152_r2_tgt_label_{order_name}", event_log_path=str(tgt_log))
        try:
            monkeypatch.setattr(tgt_sdk, "_has_unprojected_jsonl_writes", lambda: True)
            before_pairs = {
                (e["src_label"], e["tgt_label"])
                for e in tgt_sdk._journal_truth_snapshot()["edges"]
                if e["rel"] == "ownedBy" and e["src"] == "a_tgt" and e["tgt"] == "b_tgt"
            }
            assert before_pairs == {("Object", "Subject"), ("Object", "Object")}
            with tgt_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:06Z", "event_id": "t6",
                    "src": "a_tgt", "tgt": "b_tgt", "target_label": "Subject", "edge_type": "ownedBy",
                }) + "\n")
            surviving = [
                (e["src_label"], e["tgt_label"])
                for e in tgt_sdk._journal_truth_snapshot()["edges"]
                if e["rel"] == "ownedBy" and e["src"] == "a_tgt" and e["tgt"] == "b_tgt"
            ]
            assert surviving == [("Object", "Object")]
            tgt_sdk._get_proj().rebuild_all(str(tgt_dir), confirm_destructive=True)
            g = tgt_sdk._get_proj().g
            assert g.ro_query("MATCH (:Object {id:'a_tgt'})-[r:ownedBy]->(:Subject {id:'b_tgt'}) RETURN count(r)").result_set[0][0] == 0
            assert g.ro_query("MATCH (:Object {id:'a_tgt'})-[r:ownedBy]->(:Object {id:'b_tgt'}) RETURN count(r)").result_set[0][0] == 1
        finally:
            tgt_sdk.close()


def test_17152_r3_typed_updates_alias_cleanup_repoint_and_mutation_coverage(tmp_path, monkeypatch):
    import json

    # 1. Pre-delete URL alias canonicalization (kills "Disable alias resolution").
    alias_log = tmp_path / "test_17152_r3_alias.jsonl"
    alias_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "al1", "id": "s_al", "url": "https://example.com/s_al", "name": "S", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "al2", "id": "t_al", "name": "T", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "al3", "src": "https://example.com/s_al", "tgt": "t_al", "src_label": "Subject", "tgt_label": "Subject", "edge_type": "ownedBy", "idx": 0},
    ]
    alias_log.write_text("\n".join(json.dumps(e) for e in alias_events) + "\n", encoding="utf-8")
    alias_sdk = TortoiseSDK(db_path=str(tmp_path / "r3_alias.db"), namespace="test_17152_r3_alias", event_log_path=str(alias_log))
    try:
        monkeypatch.setattr(alias_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        edges = {(e["src"], e["tgt"], e["src_label"], e["tgt_label"]) for e in alias_sdk._journal_truth_snapshot()["edges"]}
        assert edges == {("s_al", "t_al", "Subject", "Subject")}
        assert alias_sdk._has_edge_in_record("s_al", "t_al", "ownedBy") is True
    finally:
        alias_sdk.close()

    # 2. Colliding IDs requiring alternate spellings src_label / tgt_label (kills ignoring either spelling).
    alt_log = tmp_path / "test_17152_r3_alt_lbl.jsonl"
    alt_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "sp1", "id": "alt_s", "name": "Subj S", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "sp2", "id": "alt_s", "name": "Obj S", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "sp3", "id": "alt_t", "name": "Subj T", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:04Z", "event_id": "sp4", "id": "alt_t", "name": "Obj T", "objectKind": "core:Team"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "sp5", "src": "alt_s", "tgt": "alt_t", "src_label": "Subject", "tgt_label": "Subject", "edge_type": "ownedBy", "idx": 0},
    ]
    alt_log.write_text("\n".join(json.dumps(e) for e in alt_events) + "\n", encoding="utf-8")
    alt_sdk = TortoiseSDK(db_path=str(tmp_path / "r3_alt.db"), namespace="test_17152_r3_alt_lbl", event_log_path=str(alt_log))
    try:
        monkeypatch.setattr(alt_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        edges = {(e["rel"], e["src"], e["tgt"], e["src_label"], e["tgt_label"]) for e in alt_sdk._journal_truth_snapshot()["edges"]}
        assert edges == {("ownedBy", "alt_s", "alt_t", "Subject", "Subject")}
    finally:
        alt_sdk.close()

    # 3. Missing pinned source, missing pinned target, cross-label URL alias create, and DirectEdgeRepoint missing target (R2 P2-3).
    ph_dir = tmp_path / "test_17152_r3_phantom"
    ph_dir.mkdir()
    ph_log = ph_dir / "events.jsonl"
    ph_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "ph1", "id": "ph_s", "name": "Obj S", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "ph2", "id": "ph_t", "name": "Subj T", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "ph3", "src": "ph_s", "tgt": "ph_t", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:04Z", "event_id": "ph4", "id": "ph_s2", "name": "Subj S2", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:05Z", "event_id": "ph5", "id": "ph_t2", "name": "Obj T2", "objectKind": "core:Team"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:06Z", "event_id": "ph6", "src": "ph_s2", "tgt": "ph_t2", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:07Z", "event_id": "ph7", "id": "ph_u", "url": "https://example.com/ph_u", "name": "Subj U", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:08Z", "event_id": "ph8", "src": "https://example.com/ph_u", "tgt": "ph_t", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:09Z", "event_id": "ph9", "id": "rp_p", "point": {"id": "rp_p", "content": "Claim", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:10Z", "event_id": "ph10", "id": "rp_x", "name": "Obj X", "objectKind": "core:WorkItem"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:11Z", "event_id": "ph11", "src": "rp_p", "tgt": "rp_x", "source_label": "Point", "target_label": "Event", "edge_type": "aboutAction"},
    ]
    ph_log.write_text("\n".join(json.dumps(e) for e in ph_events) + "\n", encoding="utf-8")
    ph_sdk = TortoiseSDK(db_path=str(tmp_path / "r3_phantom.db"), namespace="test_17152_r3_phantom", event_log_path=str(ph_log))
    try:
        monkeypatch.setattr(ph_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert ph_sdk._journal_truth_snapshot()["edges"] == []
        ph_sdk._get_proj().rebuild_all(str(ph_dir), confirm_destructive=True)
        assert ph_sdk._get_proj().g.ro_query(
            "MATCH ()-[r:ownedBy|aboutAction]->() RETURN count(r)"
        ).result_set[0][0] == 0
    finally:
        ph_sdk.close()

    # 4. R2 P2-1: Point mutations hit typed_nodes[("Point", px)] even when Object(px) was registered after it.
    # Also assert visible Object BEFORE deletion so unconditional nodes[nkey] overwrite is killed.
    pt_log = tmp_path / "test_17152_r3_pt_upd.jsonl"
    pt_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "pu1", "id": "px", "point": {"id": "px", "content": "old", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "pu2", "id": "px", "name": "Obj PX", "objectKind": "core:goal"},
        {"type": "PointRevised", "ts": "2026-12-26T00:00:03Z", "event_id": "pu3", "id": "px", "new_content": "new"},
        {"type": "PointRetracted", "ts": "2026-12-26T00:00:04Z", "event_id": "pu4", "id": "px"},
    ]
    pt_log.write_text("\n".join(json.dumps(e) for e in pt_events) + "\n", encoding="utf-8")
    pt_sdk = TortoiseSDK(db_path=str(tmp_path / "r3_pt.db"), namespace="test_17152_r3_pt_upd", event_log_path=str(pt_log))
    try:
        monkeypatch.setattr(pt_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap_before = pt_sdk._journal_truth_snapshot()
        assert snap_before["labels"]["px"] == "Object"
        assert snap_before["nodes"]["px"]["name"] == "Obj PX"
        assert "content" not in snap_before["nodes"]["px"]
        with pt_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "EntityMutated", "ts": "2026-12-26T00:00:05Z", "event_id": "pu5", "op": "delete", "id": "px", "label": "Object"}) + "\n")
        snap = pt_sdk._journal_truth_snapshot()
        assert snap["labels"]["px"] == "Point"
        assert snap["nodes"]["px"]["content"] == "new"
        assert snap["nodes"]["px"]["status"] == "retracted"
    finally:
        pt_sdk.close()

    # 5. R2 P2-2: deleting Subject(sx) drops its stale URL alias while preserving Object(sx)->Subject(sy).
    sa_log = tmp_path / "test_17152_r3_stale_alias.jsonl"
    sa_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "sa1", "id": "sx", "url": "https://example.com/stale_u", "name": "Subj SX", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "sa2", "id": "sx", "name": "Obj SX", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "sa3", "id": "sy", "name": "Subj SY", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "sa4", "src": "sx", "tgt": "sy", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy", "idx": 0},
        {"type": "EntityMutated", "ts": "2026-12-26T00:00:05Z", "event_id": "sa5", "op": "delete", "id": "sx", "label": "Subject"},
    ]
    sa_log.write_text("\n".join(json.dumps(e) for e in sa_events) + "\n", encoding="utf-8")
    sa_sdk = TortoiseSDK(db_path=str(tmp_path / "r3_sa.db"), namespace="test_17152_r3_stale_alias", event_log_path=str(sa_log))
    try:
        monkeypatch.setattr(sa_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert sa_sdk._has_edge_in_record("https://example.com/stale_u", "sy", "ownedBy") is False
        assert sa_sdk._has_edge_in_record("sx", "sy", "ownedBy") is True
    finally:
        sa_sdk.close()


def test_17152_r4_absent_pins_alias_labels_url_rev_delete_merge_and_scaling(tmp_path, monkeypatch):
    import json
    import time

    # 1. R3 P2-1 + surviving repoint-source & Point-state mutation coverage.
    # Reject completely absent pinned endpoints AND missing pinned repoint source,
    # while keeping unpinned legacy DirectEdgeCreated working.
    ab_dir = tmp_path / "test_17152_r4_absent_pins"
    ab_dir.mkdir()
    ab_log = ab_dir / "events.jsonl"
    ab_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "ab1", "id": "ab_s", "name": "S", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "ab2", "id": "ab_o", "name": "O", "objectKind": "core:goal"},
        # Completely absent pinned Object source
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "ab3", "src": "ghost_obj", "tgt": "ab_s", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        # Completely absent pinned Subject target
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "ab4", "src": "ab_o", "tgt": "ghost_subj", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        # Completely absent pinned Event repoint target
        {"type": "PointAdded", "ts": "2026-12-26T00:00:05Z", "event_id": "ab5", "id": "ab_p", "point": {"id": "ab_p", "content": "Claim", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "ab6", "src": "ab_p", "tgt": "ghost_ev", "source_label": "Point", "target_label": "Event", "edge_type": "aboutAction"},
        # Missing pinned repoint source (Object exists, Point does not)
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:07Z", "event_id": "ab7", "id": "rp_s_obj", "name": "Obj Src", "objectKind": "core:WorkItem"},
        {"type": "EventRecorded", "ts": "2026-12-26T00:00:08Z", "event_id": "ab8", "event": {"id": "rp_ev", "eventId": "rp_ev", "eventKind": "decision", "summary": "Dec"}},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:09Z", "event_id": "ab9", "src": "rp_s_obj", "tgt": "rp_ev", "source_label": "Point", "target_label": "Event", "edge_type": "aboutAction"},
    ]
    ab_log.write_text("\n".join(json.dumps(e) for e in ab_events) + "\n", encoding="utf-8")
    ab_sdk = TortoiseSDK(db_path=str(tmp_path / "r4_ab.db"), namespace="test_17152_r4_absent", event_log_path=str(ab_log))
    try:
        monkeypatch.setattr(ab_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert ab_sdk._journal_truth_snapshot()["edges"] == []
        assert ab_sdk._has_edge_in_record("ghost_obj", "ab_s", "ownedBy") is False
        assert ab_sdk._has_edge_in_record("ab_o", "ghost_subj", "ownedBy") is False
        assert ab_sdk._has_edge_in_record("ab_p", "ghost_ev", "aboutAction") is False
        assert ab_sdk._has_edge_in_record("rp_s_obj", "rp_ev", "aboutAction") is False
        ab_sdk._get_proj().rebuild_all(str(ab_dir), confirm_destructive=True)
        assert ab_sdk._get_proj().g.ro_query("MATCH ()-[r:ownedBy|aboutAction]->() RETURN count(r)").result_set[0][0] == 0

        # Unpinned legacy DirectEdgeCreated still resolves cleanly when absent.
        with ab_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:10Z", "event_id": "ab10", "src": "legacy_a", "tgt": "legacy_b", "edge_type": "IMPL"}) + "\n")
        assert ab_sdk._has_edge_in_record("legacy_a", "legacy_b", "IMPL") is True
    finally:
        ab_sdk.close()

    # 2. Surviving mutation killers: PointSuperseded, PointInvalidated, and explicit EntityMutated state label.
    ps_log = tmp_path / "test_17152_r4_pt_lifecycle.jsonl"
    ps_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "pl1", "id": "ps_id", "point": {"id": "ps_id", "content": "c1", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "pl2", "id": "ps_id", "name": "Obj PS", "objectKind": "core:goal"},
        {"type": "PointSuperseded", "ts": "2026-12-26T00:00:03Z", "event_id": "pl3", "id": "ps_id"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:04Z", "event_id": "pl4", "id": "pi_id", "point": {"id": "pi_id", "content": "c2", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:05Z", "event_id": "pl5", "id": "pi_id", "name": "Obj PI", "objectKind": "core:goal"},
        {"type": "PointInvalidated", "ts": "2026-12-26T00:00:06Z", "event_id": "pl6", "id": "pi_id"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:07Z", "event_id": "pl7", "id": "em_id", "name": "old_obj", "objectKind": "core:goal"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:08Z", "event_id": "pl8", "id": "em_id", "point": {"id": "em_id", "content": "c3", "pointKind": "statement", "status": "live"}},
        {"type": "EntityMutated", "ts": "2026-12-26T00:00:09Z", "event_id": "pl9", "op": "rename", "id": "em_id", "label": "Object", "state": {"name": "new_obj"}},
    ]
    ps_log.write_text("\n".join(json.dumps(e) for e in ps_events) + "\n", encoding="utf-8")
    ps_sdk = TortoiseSDK(db_path=str(tmp_path / "r4_ps.db"), namespace="test_17152_r4_ps", event_log_path=str(ps_log))
    try:
        monkeypatch.setattr(ps_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        before = ps_sdk._journal_truth_snapshot()
        assert before["labels"]["em_id"] == "Point"
        assert before["nodes"]["em_id"].get("name") != "new_obj"
        assert before["labels"]["ps_id"] == "Object"
        assert before["labels"]["pi_id"] == "Object"
        with ps_log.open("a", encoding="utf-8") as fh:
            for eid, nid, dlbl in (("pl10", "ps_id", "Object"), ("pl11", "pi_id", "Object"), ("pl12", "em_id", "Point")):
                fh.write(json.dumps({"type": "EntityMutated", "ts": "2026-12-26T00:00:10Z", "event_id": eid, "op": "delete", "id": nid, "label": dlbl}) + "\n")
        after = ps_sdk._journal_truth_snapshot()
        assert after["nodes"]["ps_id"]["status"] == "superseded"
        assert after["nodes"]["ps_id"]["outdated"] is True
        assert after["nodes"]["pi_id"]["outdated"] is True
        assert after["labels"]["em_id"] == "Object"
        assert after["nodes"]["em_id"]["name"] == "new_obj"
    finally:
        ps_sdk.close()

    # 3. R3 P2-2: label-preserving alias lookup on source and target.
    al_log = tmp_path / "test_17152_r4_alias_lbl.jsonl"
    al_events = [
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "al1", "id": "s_col", "url": "https://example.com/u_src", "name": "Subj S", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:02Z", "event_id": "al2", "id": "s_col", "name": "Obj S", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "al3", "id": "t_col", "name": "Subj T", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "al4", "src": "s_col", "tgt": "t_col", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:05Z", "event_id": "al5", "id": "s2_col", "name": "Obj S2", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:06Z", "event_id": "al6", "id": "tx_col", "url": "https://example.com/u_tgt", "name": "Subj TX", "subjectKind": "naturalPerson"},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:07Z", "event_id": "al7", "id": "tx_col", "name": "Obj TX", "objectKind": "core:Team"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:08Z", "event_id": "al8", "src": "s2_col", "tgt": "tx_col", "source_label": "Object", "target_label": "Object", "edge_type": "ownedBy"},
    ]
    al_log.write_text("\n".join(json.dumps(e) for e in al_events) + "\n", encoding="utf-8")
    al_sdk = TortoiseSDK(db_path=str(tmp_path / "r4_al.db"), namespace="test_17152_r4_al", event_log_path=str(al_log))
    try:
        monkeypatch.setattr(al_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert al_sdk._has_edge_in_record("https://example.com/u_src", "t_col", "ownedBy") is False
        assert al_sdk._has_edge_in_record("s_col", "t_col", "ownedBy") is True
        assert al_sdk._has_edge_in_record("s2_col", "https://example.com/u_tgt", "ownedBy") is False
        assert al_sdk._has_edge_in_record("s2_col", "tx_col", "ownedBy") is True
    finally:
        al_sdk.close()

    # 4. R3 P2-3: EntityMutated URL revision refreshes alias index on both labeled and unlabeled paths.
    for mode, label_kw in (("labeled", {"label": "Subject"}), ("unlabeled", {})):
        uv_dir = tmp_path / f"test_17152_r4_urlrev_{mode}"
        uv_dir.mkdir()
        uv_log = uv_dir / "events.jsonl"
        uv_events = [
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "uv1", "id": "uv_s", "url": "https://example.com/old_u", "name": "S", "subjectKind": "naturalPerson"},
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "uv2", "id": "uv_t", "name": "T", "subjectKind": "naturalPerson"},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "uv3", "src": "uv_s", "tgt": "uv_t", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
            {"type": "EntityMutated", "ts": "2026-12-26T00:00:04Z", "event_id": "uv4", "op": "revise", "id": "uv_s", **label_kw, "state": {"url": "https://example.com/new_u"}},
        ]
        uv_log.write_text("\n".join(json.dumps(e) for e in uv_events) + "\n", encoding="utf-8")
        uv_sdk = TortoiseSDK(db_path=str(tmp_path / f"r4_uv_{mode}.db"), namespace=f"test_17152_r4_uv_{mode}", event_log_path=str(uv_log))
        try:
            monkeypatch.setattr(uv_sdk, "_has_unprojected_jsonl_writes", lambda: True)
            assert uv_sdk._has_edge_in_record("https://example.com/old_u", "uv_t", "ownedBy") is False
            assert uv_sdk._has_edge_in_record("https://example.com/new_u", "uv_t", "ownedBy") is True
            if label_kw:
                uv_sdk._get_proj().rebuild_all(str(uv_dir), confirm_destructive=True)
                assert uv_sdk._get_proj().g.ro_query("MATCH (s:Subject {id:'uv_s'}) RETURN s.url").result_set[0][0] == "https://example.com/new_u"
        finally:
            uv_sdk.close()

    # 5. R3 P2-4: same-label alias collision on entity delete + Event primary-before-secondary & secondary fallback.
    for mode, label_kw in (("labeled", {"label": "Subject"}), ("unlabeled", {})):
        sd_dir = tmp_path / f"test_17152_r4_samedel_{mode}"
        sd_dir.mkdir()
        sd_log = sd_dir / "events.jsonl"
        sd_events = [
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "sd1", "id": "sd_s", "url": "https://example.com/shared_u", "name": "Owner", "subjectKind": "naturalPerson"},
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "sd2", "id": "https://example.com/shared_u", "name": "UrlId", "subjectKind": "naturalPerson"},
            {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "sd3", "id": "sd_t", "name": "Target", "subjectKind": "naturalPerson"},
            {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "sd4", "src": "sd_s", "tgt": "sd_t", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
            {"type": "EntityMutated", "ts": "2026-12-26T00:00:05Z", "event_id": "sd5", "op": "delete", "id": "https://example.com/shared_u", **label_kw},
        ]
        sd_log.write_text("\n".join(json.dumps(e) for e in sd_events) + "\n", encoding="utf-8")
        sd_sdk = TortoiseSDK(db_path=str(tmp_path / f"r4_sd_{mode}.db"), namespace=f"test_17152_r4_sd_{mode}", event_log_path=str(sd_log))
        try:
            monkeypatch.setattr(sd_sdk, "_has_unprojected_jsonl_writes", lambda: True)
            snap = sd_sdk._journal_truth_snapshot()
            assert "sd_s" in snap["nodes"]
            assert "https://example.com/shared_u" not in snap["nodes"]
            assert sd_sdk._has_edge_in_record("sd_s", "sd_t", "ownedBy") is True
            sd_sdk._get_proj().rebuild_all(str(sd_dir), confirm_destructive=True)
            assert sd_sdk._get_proj().g.ro_query("MATCH (:Subject {id:'sd_s'})-[r:ownedBy]->(:Subject {id:'sd_t'}) RETURN count(r)").result_set[0][0] == 1
        finally:
            sd_sdk.close()

    # Event primary-before-secondary delete and secondary eventId fallback delete.
    ev_log = tmp_path / "test_17152_r4_ev_del.jsonl"
    ev_events = [
        {"type": "EventRecorded", "ts": "2026-12-26T00:00:01Z", "event_id": "ev1", "event": {"id": "ev_a", "eventId": "ev_shared", "eventKind": "decision", "summary": "A"}},
        {"type": "EventRecorded", "ts": "2026-12-26T00:00:02Z", "event_id": "ev2", "event": {"id": "ev_shared", "eventId": "ev_b_alias", "eventKind": "decision", "summary": "B"}},
        {"type": "EventRecorded", "ts": "2026-12-26T00:00:03Z", "event_id": "ev3", "event": {"id": "ev_c", "eventId": "ev_c_alias", "eventKind": "decision", "summary": "C"}},
        {"type": "EntityMutated", "ts": "2026-12-26T00:00:04Z", "event_id": "ev4", "op": "delete", "id": "ev_shared", "label": "Event"},
        {"type": "EntityMutated", "ts": "2026-12-26T00:00:05Z", "event_id": "ev5", "op": "delete", "id": "ev_c_alias", "label": "Event"},
    ]
    ev_log.write_text("\n".join(json.dumps(e) for e in ev_events) + "\n", encoding="utf-8")
    ev_sdk = TortoiseSDK(db_path=str(tmp_path / "r4_ev.db"), namespace="test_17152_r4_ev", event_log_path=str(ev_log))
    try:
        monkeypatch.setattr(ev_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap = ev_sdk._journal_truth_snapshot()
        assert "ev_shared" in snap["nodes"]
        assert "ev_b_alias" not in snap["nodes"]
        assert "ev_c_alias" not in snap["nodes"]
    finally:
        ev_sdk.close()

    # 6. R3 P2-5: PointsMerged is scoped to Point and preserves colliding Object(x)->Subject(z).
    pm_dir = tmp_path / "test_17152_r4_pts_merged"
    pm_dir.mkdir()
    pm_log = pm_dir / "events.jsonl"
    pm_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "pm1", "id": "pm_x", "point": {"id": "pm_x", "content": "Merge me", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "pm2", "id": "keep_p", "point": {"id": "keep_p", "content": "Keep", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:03Z", "event_id": "pm3", "id": "pm_x", "name": "Obj X", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:04Z", "event_id": "pm4", "id": "pm_z", "name": "Subj Z", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "pm5", "src": "pm_x", "tgt": "pm_z", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "PointsMerged", "ts": "2026-12-26T00:00:06Z", "event_id": "pm6", "keep_id": "keep_p", "merge_ids": ["pm_x"]},
    ]
    pm_log.write_text("\n".join(json.dumps(e) for e in pm_events) + "\n", encoding="utf-8")
    pm_sdk = TortoiseSDK(db_path=str(tmp_path / "r4_pm.db"), namespace="test_17152_r4_pm", event_log_path=str(pm_log))
    try:
        monkeypatch.setattr(pm_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap = pm_sdk._journal_truth_snapshot()
        assert snap["labels"]["pm_x"] == "Object"
        assert pm_sdk._has_edge_in_record("pm_x", "pm_z", "ownedBy") is True
        assert pm_sdk._owned_by_path_jsonl(["pm_x"], {"pm_z"}, max_hops=4) is True
        pm_sdk._get_proj().rebuild_all(str(pm_dir), confirm_destructive=True)
        g = pm_sdk._get_proj().g
        assert g.ro_query("MATCH (:Point {id:'pm_x'}) RETURN count(*)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Object {id:'pm_x'})-[r:ownedBy]->(:Subject {id:'pm_z'}) RETURN count(r)").result_set[0][0] == 1
    finally:
        pm_sdk.close()

    # 7. R3 P2-6 + R4 P2-4: multi-size scaling growth check (kills full typed_nodes scan mutant).
    def _bench_chain(node_count: int) -> float:
        import statistics

        lp = tmp_path / f"test_17152_r5_scale_{node_count}.jsonl"
        lines = [
            json.dumps({"type": "SubjectAdded", "ts": "2026-12-26T00:00:01Z", "event_id": f"sn{node_count}_{i}", "id": f"s_{i}", "name": f"S{i}", "subjectKind": "naturalPerson"})
            for i in range(node_count)
        ] + [
            json.dumps({"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:02Z", "event_id": f"se{node_count}_{i}", "src": f"s_{i}", "tgt": f"s_{i + 1}", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"})
            for i in range(node_count - 1)
        ]
        lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sc_sdk = TortoiseSDK(db_path=str(tmp_path / f"r5_scale_{node_count}.db"), namespace=f"test_17152_r5_scale_{node_count}", event_log_path=str(lp))
        try:
            monkeypatch.setattr(sc_sdk, "_has_unprojected_jsonl_writes", lambda: True)
            samples = []
            for _ in range(5):
                t0 = time.process_time()
                snap = sc_sdk._journal_truth_snapshot()
                samples.append(time.process_time() - t0)
                assert len(snap["edges"]) == node_count - 1
            return statistics.median(samples)
        finally:
            sc_sdk.close()

    med_250 = _bench_chain(250)
    med_2000 = _bench_chain(2000)
    assert med_2000 < 0.25, f"expected linear-time snapshot at n=2000 (<0.25s CPU), got {med_2000:.4f}s"
    assert med_2000 < max(med_250 * 24, 0.08), (
        f"expected linear growth from n=250 ({med_250:.4f}s) to n=2000 ({med_2000:.4f}s)"
    )


def test_17152_r5_unresolved_fallback_invalid_labels_and_ambiguous_url_revision(tmp_path, monkeypatch):
    import json

    # 1. R4 P2-1: raw-key fallback in _has_edge_in_record applies only to genuinely unresolved endpoints.
    rk_log = tmp_path / "test_17152_r5_rawkey.jsonl"
    rk_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "rk1", "id": "pt_p", "point": {"id": "pt_p", "content": "Claim", "pointKind": "statement", "status": "live"}},
        {"type": "EventRecorded", "ts": "2026-12-26T00:00:02Z", "event_id": "rk2", "event": {"id": "ev_a", "eventId": "x_col", "eventKind": "decision", "summary": "A"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:03Z", "event_id": "rk3", "id": "x_col", "name": "Obj X", "objectKind": "core:goal"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "rk4", "src": "pt_p", "tgt": "ev_a", "source_label": "Point", "target_label": "Event", "edge_type": "aboutAction"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:05Z", "event_id": "rk5", "src": "ev_a", "tgt": "pt_p", "source_label": "Event", "target_label": "Point", "edge_type": "related"},
    ]
    rk_log.write_text("\n".join(json.dumps(e) for e in rk_events) + "\n", encoding="utf-8")
    rk_sdk = TortoiseSDK(db_path=str(tmp_path / "r5_rk.db"), namespace="test_17152_r5_rk", event_log_path=str(rk_log))
    try:
        monkeypatch.setattr(rk_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert rk_sdk._has_edge_in_record("pt_p", "x_col", "aboutAction") is False
        assert rk_sdk._has_edge_in_record("pt_p", "ev_a", "aboutAction") is True
        assert rk_sdk._has_edge_in_record("x_col", "pt_p", "related") is False
        assert rk_sdk._has_edge_in_record("ev_a", "pt_p", "related") is True
    finally:
        rk_sdk.close()

    # 2. R4 P2-2: supplied invalid edge label pins ("Bogus") are rejected in JSONL and rebuild_all.
    bg_dir = tmp_path / "test_17152_r5_bogus_lbl"
    bg_dir.mkdir()
    bg_log = bg_dir / "events.jsonl"
    bg_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "bg1", "id": "bg_o", "name": "Obj", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "bg2", "id": "bg_s", "name": "Subj", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "bg3", "src": "bg_o", "tgt": "bg_s", "source_label": "Bogus", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "bg4", "src": "bg_o", "tgt": "bg_s", "source_label": "Object", "target_label": "Bogus", "edge_type": "ownedBy"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:05Z", "event_id": "bg5", "id": "bg_p", "point": {"id": "bg_p", "content": "Claim", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:05Z", "event_id": "bg5b", "id": "bg_p2", "point": {"id": "bg_p2", "content": "Claim 2", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "bg6", "src": "bg_p", "tgt": "bg_s", "source_label": "Point", "target_label": "Bogus", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "bg6b", "src": "bg_p", "tgt": "bg_p2", "source_label": "Point", "target_label": "Bogus", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "bg6c", "src": "bg_p", "tgt": "bg_p2", "source_label": "Bogus", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "bg6d", "src": "bg_p", "tgt": "bg_s", "source_label": "Point", "target_label": "Object", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "bg6e", "src": "bg_p", "tgt": "bg_p2", "source_label": "Object", "target_label": "Point", "edge_type": "IMPL"},
    ]
    bg_log.write_text("\n".join(json.dumps(e) for e in bg_events) + "\n", encoding="utf-8")
    bg_sdk = TortoiseSDK(db_path=str(tmp_path / "r5_bg.db"), namespace="test_17152_r5_bg", event_log_path=str(bg_log))
    try:
        monkeypatch.setattr(bg_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert bg_sdk._journal_truth_snapshot()["edges"] == []
        assert bg_sdk._has_edge_in_record("bg_o", "bg_s", "ownedBy") is False
        assert bg_sdk._has_edge_in_record("bg_p", "bg_s", "aboutAction") is False
        assert bg_sdk._has_edge_in_record("bg_p", "bg_p2", "IMPL") is False
        assert bg_sdk._has_edge_in_record("bg_p", "bg_s", "IMPL") is False
        bg_sdk._get_proj().rebuild_all(str(bg_dir), confirm_destructive=True)
        assert bg_sdk._get_proj().g.ro_query("MATCH ()-[r:ownedBy|aboutAction|IMPL]->() RETURN count(r)").result_set[0][0] == 0

        # Valid edge must NOT be deleted by a DirectEdgeDeleted with source_label="Bogus".
        with bg_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:07Z", "event_id": "bg7", "src": "bg_o", "tgt": "bg_s", "source_label": "Object", "target_label": "Subject", "edge_type": "ownedBy"}) + "\n")
            fh.write(json.dumps({"type": "DirectEdgeDeleted", "ts": "2026-12-26T00:00:08Z", "event_id": "bg8", "src": "bg_o", "tgt": "bg_s", "source_label": "Bogus", "target_label": "Subject", "edge_type": "ownedBy"}) + "\n")
        assert bg_sdk._has_edge_in_record("bg_o", "bg_s", "ownedBy") is True
        bg_sdk._get_proj().rebuild_all(str(bg_dir), confirm_destructive=True)
        assert bg_sdk._get_proj().g.ro_query("MATCH (:Object {id:'bg_o'})-[r:ownedBy]->(:Subject {id:'bg_s'}) RETURN count(r)").result_set[0][0] == 1

        # delete_only DirectEdgeRepoint with invalid label pin must NOT delete a valid edge.
        with bg_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "PointAdded", "ts": "2026-12-26T00:00:09Z", "event_id": "bg9", "id": "bg_old", "point": {"id": "bg_old", "content": "Old", "pointKind": "statement", "status": "live"}}) + "\n")
            fh.write(json.dumps({"type": "PointAdded", "ts": "2026-12-26T00:00:10Z", "event_id": "bg10", "id": "bg_tgt_pt", "point": {"id": "bg_tgt_pt", "content": "Tgt", "pointKind": "statement", "status": "live"}}) + "\n")
            fh.write(json.dumps({"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:11Z", "event_id": "bg11", "src": "bg_old", "tgt": "bg_tgt_pt", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"}) + "\n")
            fh.write(json.dumps({"type": "PointRetracted", "ts": "2026-12-26T00:00:12Z", "event_id": "bg12", "id": "bg_old"}) + "\n")
            fh.write(json.dumps({"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:13Z", "event_id": "bg13", "src": "bg_old", "tgt": "bg_tgt_pt", "edge_type": "aboutAction", "delete_only": True, "target_label": "Bogus"}) + "\n")
            fh.write(json.dumps({"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:14Z", "event_id": "bg14", "src": "bg_old", "tgt": "bg_tgt_pt", "edge_type": "aboutAction", "delete_only": True, "source_label": "Bogus"}) + "\n")
        assert bg_sdk._has_edge_in_record("bg_old", "bg_tgt_pt", "aboutAction") is True
        bg_sdk._get_proj().rebuild_all(str(bg_dir), confirm_destructive=True)
        assert bg_sdk._get_proj().g.ro_query("MATCH (:Point {id:'bg_old'})-[r:aboutAction]->(:Point {id:'bg_tgt_pt'}) RETURN count(r)").result_set[0][0] == 1
    finally:
        bg_sdk.close()

    # 3. R4 P2-3: ambiguous unlabeled URL revision refreshes alias index when Subject is visible.
    au_log = tmp_path / "test_17152_r5_ambig_url.jsonl"
    au_events = [
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:01Z", "event_id": "au1", "id": "amb_u", "name": "Obj U", "objectKind": "core:goal"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "au2", "id": "amb_u", "url": "https://example.com/amb_old", "name": "Subj U", "subjectKind": "naturalPerson"},
        {"type": "SubjectAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "au3", "id": "amb_t", "name": "Subj T", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "au4", "src": "amb_u", "tgt": "amb_t", "source_label": "Subject", "target_label": "Subject", "edge_type": "ownedBy"},
        {"type": "EntityMutated", "ts": "2026-12-26T00:00:05Z", "event_id": "au5", "op": "revise", "id": "amb_u", "state": {"url": "https://example.com/amb_new"}},
    ]
    au_log.write_text("\n".join(json.dumps(e) for e in au_events) + "\n", encoding="utf-8")
    au_sdk = TortoiseSDK(db_path=str(tmp_path / "r5_au.db"), namespace="test_17152_r5_au", event_log_path=str(au_log))
    try:
        monkeypatch.setattr(au_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert au_sdk._has_edge_in_record("https://example.com/amb_old", "amb_t", "ownedBy") is False
        assert au_sdk._has_edge_in_record("https://example.com/amb_new", "amb_t", "ownedBy") is True
    finally:
        au_sdk.close()


def test_17152_r7_repoint_parity_and_structural_moves(tmp_path, monkeypatch):
    """R6 parity fixes: structural DirectEdgeRepoint moves, pinned delete_only/structural checks, and old_src/old_tgt removal."""
    import json

    # 1. Structural aboutAction MOVE + tgt_label alternate spelling (Findings 1 & 2).
    m_dir = tmp_path / "test_17152_r7_move"
    m_dir.mkdir()
    m_log = m_dir / "events.jsonl"
    m_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "m1", "id": "a", "point": {"id": "a", "content": "A", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "m2", "id": "b", "point": {"id": "b", "content": "B", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "m3", "id": "c", "point": {"id": "c", "content": "C", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "m4", "src": "a", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointSuperseded", "ts": "2026-12-26T00:00:05Z", "event_id": "m5", "id": "a", "new_id": "c"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "m6", "src": "a", "tgt": "b", "tgt_label": "Point", "edge_type": "aboutAction"},
        # Derivable aboutObject move by name + mismatched target_label="Point" rejection.
        {"type": "PointAdded", "ts": "2026-12-26T00:00:07Z", "event_id": "m7", "id": "da", "point": {"id": "da", "content": "DA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:08Z", "event_id": "m8", "id": "dc", "point": {"id": "dc", "content": "DC", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:09Z", "event_id": "m9", "id": "do_id", "name": "Goal D", "objectKind": "core:goal"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:10Z", "event_id": "m10", "src": "da", "tgt": "do_id", "source_label": "Point", "target_label": "Object", "edge_type": "aboutObject"},
        {"type": "PointSuperseded", "ts": "2026-12-26T00:00:11Z", "event_id": "m11", "id": "da", "new_id": "dc"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:12Z", "event_id": "m12", "src": "da", "tgt": "Goal D", "target_label": "Object", "edge_type": "aboutObject"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:13Z", "event_id": "m13", "id": "da2", "point": {"id": "da2", "content": "DA2", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:14Z", "event_id": "m14", "id": "dc2", "point": {"id": "dc2", "content": "DC2", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:15Z", "event_id": "m15", "src": "da2", "tgt": "do_id", "source_label": "Point", "target_label": "Object", "edge_type": "aboutObject"},
        {"type": "PointSuperseded", "ts": "2026-12-26T00:00:16Z", "event_id": "m16", "id": "da2", "new_id": "dc2"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:17Z", "event_id": "m17", "src": "da2", "tgt": "Goal D", "target_label": "Point", "edge_type": "aboutObject"},
    ]
    m_log.write_text("\n".join(json.dumps(e) for e in m_events) + "\n", encoding="utf-8")
    m_sdk = TortoiseSDK(db_path=str(tmp_path / "r7_m.db"), namespace="test_17152_r7_m", event_log_path=str(m_log))
    try:
        monkeypatch.setattr(m_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert m_sdk._has_edge_in_record("a", "b", "aboutAction") is False
        assert m_sdk._has_edge_in_record("c", "b", "aboutAction") is True
        assert m_sdk._has_edge_in_record("da", "do_id", "aboutObject") is False
        assert m_sdk._has_edge_in_record("dc", "do_id", "aboutObject") is True
        assert m_sdk._has_edge_in_record("dc2", "do_id", "aboutObject") is False
        m_sdk._get_proj().rebuild_all(str(m_dir), confirm_destructive=True)
        g = m_sdk._get_proj().g
        assert g.ro_query("MATCH (:Point {id:'a'})-[r:aboutAction]->(:Point {id:'b'}) RETURN count(r)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Point {id:'c'})-[r:aboutAction]->(:Point {id:'b'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'da'})-[r:aboutObject]->(:Object {id:'do_id'}) RETURN count(r)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Point {id:'dc'})-[r:aboutObject]->(:Object {id:'do_id'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'dc2'})-[r:aboutObject]->(:Object {id:'do_id'}) RETURN count(r)").result_set[0][0] == 0
    finally:
        m_sdk.close()

    # 2. Mismatched valid pins on delete_only and structural DirectEdgeRepoint (Finding 2).
    p_dir = tmp_path / "test_17152_r7_pins"
    p_dir.mkdir()
    p_log = p_dir / "events.jsonl"
    p_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "p1", "id": "do_a", "point": {"id": "do_a", "content": "DOA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "p2", "id": "do_b", "point": {"id": "do_b", "content": "DOB", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:03Z", "event_id": "p3", "src": "do_a", "tgt": "do_b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointRetracted", "ts": "2026-12-26T00:00:04Z", "event_id": "p4", "id": "do_a"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:05Z", "event_id": "p5", "src": "do_a", "tgt": "do_b", "edge_type": "aboutAction", "delete_only": True, "source_label": "Object"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:06Z", "event_id": "p6", "src": "do_a", "tgt": "do_b", "edge_type": "aboutAction", "delete_only": True, "target_label": "Object"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:07Z", "event_id": "p7", "id": "ms_a", "point": {"id": "ms_a", "content": "MSA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:08Z", "event_id": "p8", "id": "ms_b", "point": {"id": "ms_b", "content": "MSB", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:09Z", "event_id": "p9", "id": "ms_c", "point": {"id": "ms_c", "content": "MSC", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:10Z", "event_id": "p10", "src": "ms_a", "tgt": "ms_b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointSuperseded", "ts": "2026-12-26T00:00:11Z", "event_id": "p11", "id": "ms_a", "new_id": "ms_c"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:12Z", "event_id": "p12", "src": "ms_a", "tgt": "ms_b", "source_label": "Object", "target_label": "Point", "edge_type": "aboutAction"},
    ]
    p_log.write_text("\n".join(json.dumps(e) for e in p_events) + "\n", encoding="utf-8")
    p_sdk = TortoiseSDK(db_path=str(tmp_path / "r7_p.db"), namespace="test_17152_r7_p", event_log_path=str(p_log))
    try:
        monkeypatch.setattr(p_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert p_sdk._has_edge_in_record("do_a", "do_b", "aboutAction") is True
        assert p_sdk._has_edge_in_record("ms_c", "ms_b", "aboutAction") is False
        p_sdk._get_proj().rebuild_all(str(p_dir), confirm_destructive=True)
        g = p_sdk._get_proj().g
        assert g.ro_query("MATCH (:Point {id:'do_a'})-[r:aboutAction]->(:Point {id:'do_b'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'ms_c'})-[r:aboutAction]->(:Point {id:'ms_b'}) RETURN count(r)").result_set[0][0] == 0
    finally:
        p_sdk.close()

    # 3. Explicit old_src/old_tgt removal on generic IMPL DirectEdgeRepoint with collision & ambiguity parity (Finding 3).
    o_dir = tmp_path / "test_17152_r7_old"
    o_dir.mkdir()
    o_log = o_dir / "events.jsonl"
    o_events = [
        {"type": "PointAdded", "ts": "2026-12-26T00:00:01Z", "event_id": "o1", "id": "ga", "point": {"id": "ga", "content": "GA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:02Z", "event_id": "o2", "id": "gb", "point": {"id": "gb", "content": "GB", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:03Z", "event_id": "o3", "id": "gc", "point": {"id": "gc", "content": "GC", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:04Z", "event_id": "o4", "src": "ga", "tgt": "gb", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:05Z", "event_id": "o5", "src": "gc", "tgt": "gb", "old_src": "ga", "old_tgt": "gb", "edge_type": "IMPL"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:06Z", "event_id": "o6", "id": "col_a", "point": {"id": "col_a", "content": "CA", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "ts": "2026-12-26T00:00:07Z", "event_id": "o7", "id": "col_a", "name": "Col Obj", "objectKind": "core:goal"},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:08Z", "event_id": "o8", "id": "col_b", "point": {"id": "col_b", "content": "CB", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "ts": "2026-12-26T00:00:09Z", "event_id": "o9", "id": "col_c", "point": {"id": "col_c", "content": "CC", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:10Z", "event_id": "o10", "src": "col_a", "tgt": "col_b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeCreated", "ts": "2026-12-26T00:00:11Z", "event_id": "o11", "src": "col_a", "tgt": "col_b", "source_label": "Object", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:12Z", "event_id": "o12", "src": "col_c", "tgt": "col_b", "old_src": "col_a", "old_tgt": "col_b", "edge_type": "IMPL"},
    ]
    o_log.write_text("\n".join(json.dumps(e) for e in o_events) + "\n", encoding="utf-8")
    o_sdk = TortoiseSDK(db_path=str(tmp_path / "r7_o.db"), namespace="test_17152_r7_o", event_log_path=str(o_log))
    try:
        monkeypatch.setattr(o_sdk, "_has_unprojected_jsonl_writes", lambda: True)
        assert o_sdk._has_edge_in_record("ga", "gb", "IMPL") is False
        assert o_sdk._has_edge_in_record("gc", "gb", "IMPL") is True
        snap_unpinned = o_sdk._journal_truth_snapshot()
        col_unpinned = {(e["src_label"], e["src"], e["tgt_label"], e["tgt"]) for e in snap_unpinned["edges"] if e["rel"] == "IMPL" and e["tgt"] == "col_b"}
        assert ("Point", "col_a", "Point", "col_b") in col_unpinned
        assert ("Object", "col_a", "Point", "col_b") in col_unpinned
        assert ("Point", "col_c", "Point", "col_b") in col_unpinned
        o_sdk._get_proj().rebuild_all(str(o_dir), confirm_destructive=True)
        g = o_sdk._get_proj().g
        assert g.ro_query("MATCH (:Point {id:'ga'})-[r:IMPL]->(:Point {id:'gb'}) RETURN count(r)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Point {id:'gc'})-[r:IMPL]->(:Point {id:'gb'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'col_a'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Object {id:'col_a'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'col_c'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 1

        # Pinned old_src removal drops ONLY (Point, col_a) -> (Point, col_b), preserving (Object, col_a).
        with o_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "DirectEdgeRepoint", "ts": "2026-12-26T00:00:13Z", "event_id": "o13", "src": "col_c", "tgt": "col_b", "old_src": "col_a", "old_tgt": "col_b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"}) + "\n")
        snap_pinned = o_sdk._journal_truth_snapshot()
        col_pinned = {(e["src_label"], e["src"], e["tgt_label"], e["tgt"]) for e in snap_pinned["edges"] if e["rel"] == "IMPL" and e["tgt"] == "col_b"}
        assert ("Point", "col_a", "Point", "col_b") not in col_pinned
        assert ("Object", "col_a", "Point", "col_b") in col_pinned
        assert ("Point", "col_c", "Point", "col_b") in col_pinned
        o_sdk._get_proj().rebuild_all(str(o_dir), confirm_destructive=True)
        g = o_sdk._get_proj().g
        assert g.ro_query("MATCH (:Point {id:'col_a'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 0
        assert g.ro_query("MATCH (:Object {id:'col_a'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 1
        assert g.ro_query("MATCH (:Point {id:'col_c'})-[r:IMPL]->(:Point {id:'col_b'}) RETURN count(r)").result_set[0][0] == 1
    finally:
        o_sdk.close()


def test_17152_r8_repoint_two_pass_and_parity(tmp_path, monkeypatch):
    """R7 parity fixes: two-pass direct-edge replay, replayed_at_terminal, incarnation reset, typed self-edge guard, and direct IMPL repoint parity."""
    import json

    r8_dir = tmp_path / "test_17152_r8"
    r8_dir.mkdir()
    r8_log = r8_dir / "events.jsonl"
    events = [
        # 1. Finding 1: structural repoint BEFORE PointSuperseded.
        {"type": "PointAdded", "id": "a", "point": {"id": "a", "content": "A", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "b", "point": {"id": "b", "content": "B", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "c", "point": {"id": "c", "content": "C", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "src": "a", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "b", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointSuperseded", "id": "a", "new_id": "c"},
        # 2a. Finding 2 (normal): reasserted aboutAction after supersede survives descriptor delete-leg.
        {"type": "PointAdded", "id": "pa", "point": {"id": "pa", "content": "PA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "pb", "point": {"id": "pb", "content": "PB", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "pc", "point": {"id": "pc", "content": "PC", "pointKind": "statement", "status": "live"}},
        {"type": "PointSuperseded", "id": "pa", "new_id": "pc"},
        {"type": "DirectEdgeCreated", "src": "pa", "tgt": "pb", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "pa", "tgt": "pb", "target_label": "Point", "edge_type": "aboutAction"},
        # 2b. Finding 2 (delete_only): reasserted edge to successor survives delete_only descriptor.
        {"type": "PointAdded", "id": "da", "point": {"id": "da", "content": "DA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "db", "point": {"id": "db", "content": "DB", "pointKind": "statement", "status": "live"}},
        {"type": "PointSuperseded", "id": "da", "new_id": "db"},
        {"type": "DirectEdgeCreated", "src": "da", "tgt": "db", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "da", "tgt": "db", "target_label": "Point", "edge_type": "aboutAction", "delete_only": True},
        # 3. Finding 3: Point recreation resets terminal state and drops pre-recreation supersede.
        {"type": "PointAdded", "id": "ra", "point": {"id": "ra", "content": "RA1", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "rb", "point": {"id": "rb", "content": "RB", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "rc", "point": {"id": "rc", "content": "RC", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "src": "ra", "tgt": "rb", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointSuperseded", "id": "ra", "new_id": "rc"},
        {"type": "DirectEdgeRepoint", "src": "ra", "tgt": "rb", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointAdded", "id": "ra", "point": {"id": "ra", "content": "RA2", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeCreated", "src": "ra", "tgt": "rb", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "ra", "tgt": "rb", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "ra", "tgt": "rb", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        # 4. Finding 4: typed self-edge guard distinguishes Point(cc) from Object(cc).
        {"type": "PointAdded", "id": "ca", "point": {"id": "ca", "content": "CA", "pointKind": "statement", "status": "live"}},
        {"type": "PointAdded", "id": "cc", "point": {"id": "cc", "content": "CC", "pointKind": "statement", "status": "live"}},
        {"type": "ObjectRegistered", "id": "cc", "name": "Obj CC", "objectKind": "core:goal"},
        {"type": "PointSuperseded", "id": "ca", "new_id": "cc"},
        {"type": "DirectEdgeRepoint", "src": "ca", "tgt": "cc", "target_label": "Object", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "ca", "tgt": "cc", "target_label": "Point", "edge_type": "aboutAction"},
        # 5. Finding 5: generic IMPL repoints (ambiguous unpinned, pinned collision, superseded hop, self-edge).
        {"type": "DirectEdgeRepoint", "src": "cc", "tgt": "b", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "src": "cc", "tgt": "c", "source_label": "Object", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "src": "a", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "DirectEdgeRepoint", "src": "b", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
    ]
    events = [{**ev, "ts": f"2026-12-26T00:00:{i:02d}Z", "event_id": f"r8_{i}"} for i, ev in enumerate(events)]
    r8_log.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "r8.db"), namespace="test_17152_r8", event_log_path=str(r8_log))
    try:
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap = sdk._journal_truth_snapshot()
        snap_edges = {(e["src_label"], e["src"], e["rel"], e["tgt_label"], e["tgt"]) for e in snap["edges"]}
        # Finding 1
        assert ("Point", "a", "aboutAction", "Point", "b") not in snap_edges
        assert ("Point", "c", "aboutAction", "Point", "b") in snap_edges
        # Finding 2
        assert ("Point", "pa", "aboutAction", "Point", "pb") in snap_edges
        assert ("Point", "pc", "aboutAction", "Point", "pb") in snap_edges
        assert ("Point", "da", "aboutAction", "Point", "db") in snap_edges
        # Finding 3
        assert snap["nodes"]["ra"].get("status") == "live"
        assert snap["nodes"]["ra"].get("outdated") is not True
        assert ("Point", "ra", "aboutAction", "Point", "rb") in snap_edges
        assert ("Point", "rc", "aboutAction", "Point", "rb") not in snap_edges
        assert ("Point", "ra", "IMPL", "Point", "rb") in snap_edges
        assert ("Point", "rc", "IMPL", "Point", "rb") not in snap_edges
        # Finding 4
        assert ("Point", "cc", "aboutAction", "Object", "cc") in snap_edges
        assert ("Point", "cc", "aboutAction", "Point", "cc") not in snap_edges
        # Finding 5
        assert not any(e[1] == "cc" and e[2] == "IMPL" and e[4] == "b" for e in snap_edges)
        assert ("Object", "cc", "IMPL", "Point", "c") in snap_edges
        assert ("Point", "c", "IMPL", "Point", "b") in snap_edges
        assert ("Point", "a", "IMPL", "Point", "b") not in snap_edges
        assert ("Point", "b", "IMPL", "Point", "b") not in snap_edges

        sdk._get_proj().rebuild_all(str(r8_dir), confirm_destructive=True)
        g = sdk._get_proj().g
        rows = g.ro_query(
            "MATCH (s)-[r:aboutAction|IMPL]->(t) "
            "RETURN labels(s)[0], s.id, type(r), labels(t)[0], t.id"
        ).result_set
        graph_edges = {(r[0], r[1], r[2], r[3], r[4]) for r in rows}
        # Finding 1
        assert ("Point", "a", "aboutAction", "Point", "b") not in graph_edges
        assert ("Point", "c", "aboutAction", "Point", "b") in graph_edges
        # Finding 2
        assert ("Point", "pa", "aboutAction", "Point", "pb") in graph_edges
        assert ("Point", "pc", "aboutAction", "Point", "pb") in graph_edges
        assert ("Point", "da", "aboutAction", "Point", "db") in graph_edges
        # Finding 3
        assert ("Point", "ra", "aboutAction", "Point", "rb") in graph_edges
        assert ("Point", "rc", "aboutAction", "Point", "rb") not in graph_edges
        assert ("Point", "ra", "IMPL", "Point", "rb") in graph_edges
        assert ("Point", "rc", "IMPL", "Point", "rb") not in graph_edges
        # Finding 4
        assert ("Point", "cc", "aboutAction", "Object", "cc") in graph_edges
        assert ("Point", "cc", "aboutAction", "Point", "cc") not in graph_edges
        # Finding 5
        assert not any(e[1] == "cc" and e[2] == "IMPL" and e[4] == "b" for e in graph_edges)
        assert ("Object", "cc", "IMPL", "Point", "c") in graph_edges
        assert ("Point", "c", "IMPL", "Point", "b") in graph_edges
        assert ("Point", "a", "IMPL", "Point", "b") not in graph_edges
        assert ("Point", "b", "IMPL", "Point", "b") not in graph_edges
    finally:
        sdk.close()


def test_17152_r9_delete_recreate_and_alias_repoint_parity(tmp_path, monkeypatch):
    """R9: pre-delete edges stay suppressed on delete+recreate, alias IMPL repoints resolve, and tests repoints stay ignored."""
    import json

    r9_dir = tmp_path / "r9_log"
    r9_dir.mkdir()
    r9_log = r9_dir / "events.jsonl"

    def _pt(pid):
        return {"type": "PointAdded", "id": pid, "point": {"id": pid, "content": pid, "pointKind": "statement", "status": "live"}}

    def _drop(pid):
        return {"type": "EntityMutated", "op": "delete", "label": "Point", "id": pid}

    events = [
        _pt("x"),
        _pt("y"),
        _pt("b"),
        _pt("t"),
        _pt("u"),
        _pt("v"),
        _pt("h"),
        # 1a. Generic direct IMPL repoint before delete+recreate Point(x).
        {"type": "DirectEdgeRepoint", "src": "x", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
        _drop("x"),
        _pt("x"),
        # 1b. DirectEdgeCreated(y -> b, aboutAction) before delete+recreate Point(y).
        {"type": "DirectEdgeCreated", "src": "y", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        _drop("y"),
        _pt("y"),
        # 1c. Structural DirectEdgeRepoint(t -> v, aboutAction) before delete+recreate target Point(v).
        {"type": "PointSuperseded", "id": "t", "new_id": "u"},
        {"type": "DirectEdgeRepoint", "src": "t", "tgt": "v", "edge_type": "aboutAction", "target_label": "Point"},
        _drop("v"),
        _pt("v"),
        # 2. Alias-addressed IMPL repoint with pinned Subject label.
        {"type": "SubjectAdded", "id": "sub", "url": "https://example.com/sub", "name": "Subject", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeRepoint", "src": "https://example.com/sub", "tgt": "b", "source_label": "Subject", "target_label": "Point", "edge_type": "IMPL"},
        # 3. DirectEdgeRepoint(tests) is ignored in both SDK snapshot and projection rebuild.
        {"type": "DirectEdgeRepoint", "src": "h", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "tests"},
    ]
    events = [{**ev, "ts": f"2026-12-26T00:00:{i:02d}Z", "event_id": f"r9_{i}"} for i, ev in enumerate(events)]
    r9_log.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "r9.db"), namespace="test_17152_r9", event_log_path=str(r9_log))
    try:
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap = sdk._journal_truth_snapshot()
        snap_edges = {(e["src_label"], e["src"], e["rel"], e["tgt_label"], e["tgt"]) for e in snap["edges"]}
        sdk._get_proj().rebuild_all(str(r9_dir), confirm_destructive=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[r:aboutAction|IMPL|tests]->(t) "
            "RETURN labels(s)[0], s.id, type(r), labels(t)[0], t.id"
        ).result_set
        graph_edges = {(r[0], r[1], r[2], r[3], r[4]) for r in rows}
        expected = {("Subject", "sub", "IMPL", "Point", "b")}
        assert snap_edges == expected
        assert graph_edges == expected
    finally:
        sdk.close()


def test_17152_r10_parity_and_mutation_killers(tmp_path, monkeypatch):
    """R10: repeated structural transfers, historical alias ownership, deleted-node fallback, nested merge, pre-reg delete, and collision weights."""
    import json

    r10_dir = tmp_path / "r10_log"
    r10_dir.mkdir()
    r10_log = r10_dir / "events.jsonl"

    def _pt(pid):
        return {"type": "PointAdded", "id": pid, "point": {"id": pid, "content": pid, "pointKind": "statement", "status": "live"}}

    def _drop(lbl, nid):
        return {"type": "EntityMutated", "op": "delete", "label": lbl, "id": nid}

    events = [
        _pt("b"),
        # P1-1a: repeated structural transfer after target delete+recreate (structural_seen must not block valid repeat).
        _pt("p1a_a"),
        _pt("p1a_c"),
        _pt("p1a_b"),
        {"type": "PointSuperseded", "id": "p1a_a", "new_id": "p1a_c"},
        {"type": "DirectEdgeRepoint", "src": "p1a_a", "tgt": "p1a_b", "edge_type": "aboutAction", "target_label": "Point"},
        _drop("Point", "p1a_b"),
        _pt("p1a_b"),
        {"type": "DirectEdgeRepoint", "src": "p1a_a", "tgt": "p1a_b", "edge_type": "aboutAction", "target_label": "Point"},
        # P1-1b: two separate source incarnations transferring to DISTINCT targets
        # (distinct so a leaked pre-delete transfer cannot hide behind the second).
        _pt("s1"),
        _pt("c1"),
        {"type": "PointSuperseded", "id": "s1", "new_id": "c1"},
        {"type": "DirectEdgeRepoint", "src": "s1", "tgt": "p1a_c", "edge_type": "aboutAction", "target_label": "Point"},
        _drop("Point", "s1"),
        _drop("Point", "c1"),
        _pt("s1"),
        _pt("c2"),
        {"type": "PointSuperseded", "id": "s1", "new_id": "c2"},
        {"type": "DirectEdgeRepoint", "src": "s1", "tgt": "b", "edge_type": "aboutAction", "target_label": "Point"},
        # P1-2a: alias repoint before delete of Subject(s), then replacement Subject(t) reuses the URL.
        {"type": "SubjectAdded", "id": "s_old", "url": "https://example.com/reassigned", "name": "Old S", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeRepoint", "src": "https://example.com/reassigned", "tgt": "b", "source_label": "Subject", "target_label": "Point", "edge_type": "IMPL"},
        _drop("Subject", "s_old"),
        {"type": "SubjectAdded", "id": "t_new", "url": "https://example.com/reassigned", "name": "New T", "subjectKind": "naturalPerson"},
        # P1-2b: delete before alias repoint, then replacement Subject(t2) reuses the URL.
        {"type": "SubjectAdded", "id": "s2_old", "url": "https://example.com/stale", "name": "Old S2", "subjectKind": "naturalPerson"},
        _drop("Subject", "s2_old"),
        {"type": "DirectEdgeRepoint", "src": "https://example.com/stale", "tgt": "b", "source_label": "Subject", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "SubjectAdded", "id": "t2_new", "url": "https://example.com/stale", "name": "New T2", "subjectKind": "naturalPerson"},
        # P1-2c: genuine same-incarnation alias followed by URL revision preserves edge on keep_s.
        {"type": "SubjectAdded", "id": "keep_s", "url": "https://example.com/keep", "name": "Keep S", "subjectKind": "naturalPerson"},
        {"type": "DirectEdgeRepoint", "src": "https://example.com/keep", "tgt": "b", "source_label": "Subject", "target_label": "Point", "edge_type": "IMPL", "weight": 0.7},
        {"type": "EntityMutated", "op": "revise", "label": "Subject", "id": "keep_s", "state": {"url": "https://example.com/keep2"}},
        # P2-1: unpinned edge on deleted Object(z) must not invent Point(z).
        {"type": "ObjectRegistered", "id": "z", "name": "Obj Z", "objectKind": "core:goal"},
        {"type": "DirectEdgeCreated", "src": "z", "tgt": "b", "edge_type": "ownedBy"},
        {"type": "DirectEdgeRepoint", "src": "z", "tgt": "b", "edge_type": "IMPL"},
        _drop("Object", "z"),
        # P2-2a: nested PointsMerged suppresses pre-merge edge after Point recreation.
        _pt("ma"),
        _pt("md"),
        {"type": "DirectEdgeCreated", "src": "ma", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "PointsMerged", "point": {"merge_ids": ["ma"], "keep_id": "md"}},
        _pt("ma"),
        # P2-2b: pre-registration delete of Point(pz) suppresses prior pinned edge once pz is registered.
        {"type": "DirectEdgeCreated", "src": "pz", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        _drop("Point", "pz"),
        _pt("pz"),
        # P2-3a: ambiguous superseded endpoint must be refused before hopping to amb_dst.
        _pt("amb_s"),
        {"type": "ObjectRegistered", "id": "amb_s", "name": "Amb Obj", "objectKind": "core:goal"},
        _pt("amb_dst"),
        {"type": "PointSuperseded", "id": "amb_s", "new_id": "amb_dst"},
        {"type": "DirectEdgeRepoint", "src": "amb_s", "tgt": "b", "edge_type": "IMPL"},
        # P2-3b & P2-3c: cross-label same-ID generic edge and colliding endpoint pairs with distinct weights.
        _pt("col_a"),
        {"type": "ObjectRegistered", "id": "col_a", "name": "Col A", "objectKind": "core:goal"},
        _pt("col_b"),
        {"type": "ObjectRegistered", "id": "col_b", "name": "Col B", "objectKind": "core:goal"},
        {"type": "DirectEdgeRepoint", "src": "col_a", "tgt": "col_a", "source_label": "Object", "target_label": "Point", "edge_type": "IMPL", "weight": 0.5},
        {"type": "DirectEdgeRepoint", "src": "col_a", "tgt": "col_b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL", "weight": 0.2},
        {"type": "DirectEdgeRepoint", "src": "col_a", "tgt": "col_b", "source_label": "Object", "target_label": "Object", "edge_type": "IMPL", "weight": 0.9},
        # P2-4: delete_only structural descriptor on a LIVE source must be skipped
        # (the live-source guard is what keeps its edge).
        _pt("dl_live"),
        _pt("dl_tgt"),
        {"type": "DirectEdgeCreated", "src": "dl_live", "tgt": "dl_tgt", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
        {"type": "DirectEdgeRepoint", "src": "dl_live", "tgt": "dl_tgt", "edge_type": "aboutAction", "target_label": "Point", "delete_only": True},
        # P2-4b: a re-created terminal source keeps its re-asserted edge (the
        # delete_only descriptor's seq precedes the hard delete).
        _pt("dl2_s"),
        _pt("dl2_t"),
        {"type": "DirectEdgeRepoint", "src": "dl2_s", "tgt": "dl2_t", "edge_type": "aboutAction", "target_label": "Point", "delete_only": True},
        _drop("Point", "dl2_s"),
        {"type": "PointAdded", "id": "dl2_s", "point": {"id": "dl2_s", "content": "dl2_s", "pointKind": "statement", "status": "retracted"}},
        {"type": "DirectEdgeCreated", "src": "dl2_s", "tgt": "dl2_t", "source_label": "Point", "target_label": "Point", "edge_type": "aboutAction"},
    ]
    events = [{**ev, "ts": f"2026-12-26T00:{i // 60:02d}:{i % 60:02d}Z", "event_id": f"r10_{i}"} for i, ev in enumerate(events)]
    r10_log.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "r10.db"), namespace="test_17152_r10", event_log_path=str(r10_log))
    try:
        monkeypatch.setattr(sdk, "_has_unprojected_jsonl_writes", lambda: True)
        snap = sdk._journal_truth_snapshot()
        snap_weighted = {
            (e["src_label"], e["src"], e["rel"], e["tgt_label"], e["tgt"], e["weight"])
            for e in snap["edges"]
        }
        assert sdk._has_edge_in_record("z", "b", "ownedBy") is False
        assert sdk._owned_by_path_jsonl(["z"], {"b"}, max_hops=3) is False

        sdk._get_proj().rebuild_all(str(r10_dir), confirm_destructive=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[r:aboutAction|IMPL|ownedBy]->(t) "
            "RETURN labels(s)[0], s.id, type(r), labels(t)[0], t.id, r.weight"
        ).result_set
        graph_weighted = {(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows}

        expected_weighted = {
            ("Point", "p1a_c", "aboutAction", "Point", "p1a_b", None),
            ("Point", "c2", "aboutAction", "Point", "b", None),
            ("Subject", "keep_s", "IMPL", "Point", "b", 0.7),
            ("Object", "col_a", "IMPL", "Point", "col_a", 0.5),
            ("Point", "col_a", "IMPL", "Point", "col_b", 0.2),
            ("Object", "col_a", "IMPL", "Object", "col_b", 0.9),
            ("Point", "dl_live", "aboutAction", "Point", "dl_tgt", None),
            ("Point", "dl2_s", "aboutAction", "Point", "dl2_t", None),
        }
        assert snap_weighted == expected_weighted
        assert graph_weighted == expected_weighted
    finally:
        sdk.close()


def test_17152_r11_historical_label_tombstone_and_attr_merge_parity(tmp_path):
    """R11: deleted-label edges cannot reattach to a new label, Event raw-id
    deletes do not tombstone a surviving Event's storage key, and repeated
    repoints merge supplied attrs (SET +=) in both replay engines."""
    import json

    r11_dir = tmp_path / "r11_log"
    r11_dir.mkdir()
    r11_log = r11_dir / "events.jsonl"

    def _pt(pid):
        return {"type": "PointAdded", "id": pid, "point": {"id": pid, "content": pid, "pointKind": "statement", "status": "live"}}

    events = [
        _pt("b"),
        # P1-1: an unpinned edge created on Object(q) must not follow Point(q)
        # after Object(q) is deleted and the id is re-used by another label.
        {"type": "ObjectRegistered", "id": "q", "name": "Obj Q", "objectKind": "core:goal"},
        {"type": "DirectEdgeCreated", "src": "q", "tgt": "b", "edge_type": "ownedBy"},
        {"type": "EntityMutated", "op": "delete", "label": "Object", "id": "q"},
        _pt("q"),
        # P1-2: deleting Event(id=shared) must not drop edges on the surviving
        # Event whose storage key is shared (id=e1, eventId=shared).
        {"type": "EventRecorded", "event": {"id": "e1", "eventId": "shared", "eventKind": "decision", "summary": "A"}},
        {"type": "EventRecorded", "event": {"id": "shared", "eventId": "second", "eventKind": "decision", "summary": "B"}},
        {"type": "DirectEdgeCreated", "src": "e1", "tgt": "b", "source_label": "Event", "target_label": "Point", "edge_type": "ownedBy"},
        {"type": "DirectEdgeRepoint", "src": "e1", "tgt": "b", "source_label": "Event", "target_label": "Point", "edge_type": "IMPL"},
        {"type": "EntityMutated", "op": "delete", "label": "Event", "id": "shared"},
        # P2-3: weight supplied on the first repoint survives a following
        # repoint that omits it (SET += semantics).
        _pt("w"),
        {"type": "DirectEdgeRepoint", "src": "w", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL", "weight": 0.72},
        {"type": "DirectEdgeRepoint", "src": "w", "tgt": "b", "source_label": "Point", "target_label": "Point", "edge_type": "IMPL"},
    ]
    events = [{**ev, "ts": f"2026-12-27T00:{i // 60:02d}:{i % 60:02d}Z", "event_id": f"r11_{i}"} for i, ev in enumerate(events)]
    r11_log.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "r11.db"), namespace="test_17152_r11", event_log_path=str(r11_log))
    try:
        sdk._has_unprojected_jsonl_writes = lambda: True
        snap = sdk._journal_truth_snapshot()
        snap_weighted = {
            (e["src_label"], e["src"], e["rel"], e["tgt_label"], e["tgt"], e["weight"])
            for e in snap["edges"]
        }
        assert sdk._has_edge_in_record("q", "b", "ownedBy") is False
        sdk._get_proj().rebuild_all(str(r11_dir), confirm_destructive=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (s)-[r:aboutAction|IMPL|ownedBy]->(t) "
            "RETURN labels(s)[0], s.id, type(r), labels(t)[0], t.id, r.weight"
        ).result_set
        graph_weighted = {(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows}
        # The surviving Event's key is its eventId (`shared` in the snapshot,
        # `e1` as its id property in the graph); both designate the same node.
        expected_snap = {
            ("Event", "shared", "ownedBy", "Point", "b", None),
            ("Event", "shared", "IMPL", "Point", "b", None),
            ("Point", "w", "IMPL", "Point", "b", 0.72),
        }
        expected_graph = {
            ("Event", "e1", "ownedBy", "Point", "b", None),
            ("Event", "e1", "IMPL", "Point", "b", None),
            ("Point", "w", "IMPL", "Point", "b", 0.72),
        }
        assert snap_weighted == expected_snap
        assert graph_weighted == expected_graph
    finally:
        sdk.close()


def test_17152_r11_projection_delete_only_source_deletion_guard(tmp_path):
    """A pass-2-resurrected aboutPoint edge at a hard-deleted point survives a
    delete_only descriptor whose seq precedes that hard delete."""
    import json

    dl_dir = tmp_path / "r11_dl_log"
    dl_dir.mkdir()
    dl_log = dl_dir / "events.jsonl"
    events = [
        {"type": "PointAdded", "id": "dl2_s", "point": {"id": "dl2_s", "content": "s", "pointKind": "statement", "status": "live", "aboutEntities": ["dl2_t"]}},
        {"type": "PointAdded", "id": "dl2_t", "point": {"id": "dl2_t", "content": "t", "name": "dl2_t", "pointKind": "statement", "status": "live"}},
        {"type": "DirectEdgeRepoint", "src": "dl2_s", "tgt": "dl2_t", "edge_type": "aboutPoint", "target_label": "Point", "delete_only": True},
        {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "dl2_s"},
        {"type": "PointAdded", "id": "dl2_s", "point": {"id": "dl2_s", "content": "s2", "pointKind": "statement", "status": "retracted"}},
    ]
    events = [{**ev, "ts": f"2026-12-27T00:00:{i:02d}Z", "event_id": f"r11_dl_{i}"} for i, ev in enumerate(events)]
    dl_log.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    sdk = TortoiseSDK(db_path=str(tmp_path / "r11_dl.db"), namespace="test_17152_r11_dl", event_log_path=str(dl_log))
    try:
        sdk._get_proj().rebuild_all(str(dl_dir), confirm_destructive=True)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (:Point {id:'dl2_s'})-[r:aboutPoint]->(:Point {id:'dl2_t'}) RETURN count(r)"
        ).result_set
        assert rows[0][0] == 1
    finally:
        sdk.close()
