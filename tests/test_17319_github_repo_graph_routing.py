"""#17319 — Wave 4A per-graph GitHub repo routing, partitioned state, isolation."""
from __future__ import annotations

import os

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("TORTOISE_ENCRYPTION_KEY",
                      "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")
os.environ.setdefault("GITHUB_CLIENT_ID", "test-client-id")
os.environ.setdefault("GITHUB_CLIENT_SECRET", "test-client-secret")

import asyncio
import json
import threading
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from tests._github_mock import MockGitHubTransport, gh_issue
from tests._http_fixtures import patched_tortoise_sdk
from tests._verdict import verdict_client
from tortoise.crypto import encrypt_token
from tortoise.hosted_api import app, _INDEX_JOBS, get_current_org
from tortoise.indexer.github_indexer import GitHubIndexer
from tortoise.sdk import TortoiseSDK

ORG = "acme"


def _provision(db_path: str, org_id: str, *, github_org: str = ORG) -> None:
    reg = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        reg._get_registry().query(
            "CREATE (t:Team {id:$id, name:$name, tier:'free', "
            "max_users:1, max_graphs:10, max_api_keys:5, max_points:10000})",
            params={"id": org_id, "name": org_id})
        reg._get_registry().query(
            "MATCH (t:Team {id:$id}) "
            "SET t.github_token_enc=$tok, t.github_org=$org",
            params={"id": org_id, "tok": encrypt_token("fake-token"),
                    "org": github_org})
    finally:
        reg.close()


def _make_graph(db_path: str, org_id: str, name: str) -> dict:
    sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        return sdk._graph_create(org_id, name, kind="custom")
    finally:
        sdk.close()


def _delete_graph(db_path: str, org_id: str, graph_id: str) -> None:
    sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        sdk._get_registry().query(
            "MATCH (g:Graph {id:$gid, org_id:$tid}) SET g.status='deleted'",
            params={"gid": graph_id, "tid": org_id})
    finally:
        sdk.close()


def _add_member(db_path: str, org_id: str, user_id: str, role: str) -> None:
    sdk = TortoiseSDK(db_path=db_path, namespace="registry")
    try:
        sdk._get_registry().query(
            "CREATE (m:Membership {user_id:$uid, org_id:$tid, "
            "status:'active', role:$role})",
            params={"uid": user_id, "tid": org_id, "role": role})
    finally:
        sdk.close()


def _org_dict(org_id: str, **extra) -> dict:
    base = {
        "org_id": org_id, "tier": "free", "key_id": "k1",
        "legacy_full_access": True, "max_users": 1, "max_graphs": 10,
        "max_teams": 1, "max_points": 10000, "max_sessions": None,
    }
    base.update(extra)
    return base


@pytest.fixture(autouse=True)
def _no_embeddings(monkeypatch):
    monkeypatch.setattr("tortoise.embeddings.compute_embedding",
                        lambda *a, **k: None)


@pytest.fixture
def env(tmp_path):
    db_path = str(tmp_path / "routing.db")
    org_id = f"test-routing-{uuid.uuid4().hex[:10]}"
    with patched_tortoise_sdk(db_path):
        _INDEX_JOBS.clear()
        current = {"org": _org_dict(org_id)}
        app.dependency_overrides[get_current_org] = lambda: current["org"]
        try:
            with verdict_client(app) as tc:
                _provision(db_path, org_id)
                ctx = SimpleNamespace(tc=tc, db_path=db_path, org_id=org_id,
                                      override=app.dependency_overrides,
                                      current=current)
                yield ctx
                _drain(tc)
        finally:
            _INDEX_JOBS.clear()
            app.dependency_overrides.pop(get_current_org, None)


def _drain(tc, timeout: float = 5.0):
    deadline = time.time() + timeout
    while _INDEX_JOBS and time.time() < deadline:
        if all(j.get("status") in ("completed", "failed")
               for j in _INDEX_JOBS.values()):
            return
        with suppress(Exception):
            tc.get("/v1/onboarding/state")
        time.sleep(0.02)


def _mock_github(monkeypatch, issues=None, repos=None):
    transport = MockGitHubTransport(
        issues=issues or [gh_issue(1), gh_issue(2)],
        repos=repos or ["acme/repo1"])

    async def _fake_get_client(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=transport)
        return self._client

    monkeypatch.setattr(GitHubIndexer, "_get_client", _fake_get_client)
    return transport


def _poll(tc, job_id, timeout=15.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        r = tc.get(f"/v1/index/github/{job_id}")
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in ("completed", "failed"):
                return last
        time.sleep(0.02)
    raise AssertionError(f"index job did not finish: {last}")


def _post(tc, path="/v1/index/github", **kwargs):
    return tc.post(path, **kwargs)


def _graph_counts(db_path: str, *, graph_name: str | None = None,
                  namespace: str | None = None):
    sdk = (TortoiseSDK(db_path=db_path, graph_name=graph_name)
           if graph_name is not None else
           TortoiseSDK(db_path=db_path, namespace=namespace))
    try:
        proj = sdk._get_proj()
        objects = proj.g.ro_query(
            "MATCH (o:Object) RETURN count(o)").result_set[0][0]
        events = proj.g.ro_query(
            "MATCH (e:Event) RETURN count(e)").result_set[0][0]
        return int(objects), int(events)
    finally:
        sdk.close()


def _state(tc):
    return tc.get("/v1/onboarding/state").json()["onboarding"]


# ── 1. Server-owned map + PUT validation ────────────────────────────────


def test_generic_onboarding_patch_cannot_mutate_repo_graph_map(env):
    from tortoise.hosted_api import _update_onboarding_state
    gid = _make_graph(env.db_path, env.org_id, "Alpha")["graph_id"]
    _update_onboarding_state(
        env.org_id, _echo=False,
        github_repo_graph_map={"acme/repo1": gid})
    before = _state(env.tc)["github_repo_graph_map"]
    assert before == {"acme/repo1": gid}
    for payload in (
        {"github_repo_graph_map": {"acme/repo1": "g_0000000000000001"}},
        {"github_repo_graph_map": {}},
    ):
        r = env.tc.patch("/v1/onboarding/state", json=payload)
        assert r.status_code == 403, r.text
        assert r.json()["detail"] == {
            "message": "server_owned_key",
            "keys": ["github_repo_graph_map"]}, r.text
    assert _state(env.tc)["github_repo_graph_map"] == before


def test_put_repo_routing_validation_and_canonicalization(env):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    # conflicting short vs full names -> 400
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"tortoise": alpha["graph_id"],
                "acme/tortoise": beta["graph_id"]}})
    assert r.status_code == 400, r.text
    # same canonical repo, same target, different case/forms -> accepted once
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"Repo1": alpha["graph_id"],
                "acme/repo1": alpha["graph_id"],
                "acme/Repo1": alpha["graph_id"]}})
    assert r.status_code == 200, r.text
    assert r.json()["github_repo_graph_map"] == {
        "acme/repo1": alpha["graph_id"]}
    assert _state(env.tc)["github_repo_graph_map"] == {
        "acme/repo1": alpha["graph_id"]}
    # github status exposes the map read-only too
    st = env.tc.get("/v1/onboarding/github/status")
    assert st.status_code == 200, st.text
    assert st.json()["github_repo_graph_map"] == {
        "acme/repo1": alpha["graph_id"]}
    # literal "default" and malformed ids rejected
    for bad in ("default", "not-a-graph", "g_123", ""):
        r = env.tc.put("/v1/onboarding/github/repo-routing", json={
            "map": {"repo1": bad}})
        assert r.status_code == 400, (bad, r.text)
    # foreign-org full name rejected before target validation
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"other/repo1": alpha["graph_id"]}})
    assert r.status_code == 400, r.text
    # missing / cross-org / deleted graph ids -> 404
    other_org = f"other-{uuid.uuid4().hex[:8]}"
    _provision(env.db_path, other_org)
    foreign = _make_graph(env.db_path, other_org, "Foreign")
    deleted = _make_graph(env.db_path, env.org_id, "Deleted")
    _delete_graph(env.db_path, env.org_id, deleted["graph_id"])
    for bad_gid in (foreign["graph_id"], deleted["graph_id"],
                    "g_deadbeefdeadbeef"):
        r = env.tc.put("/v1/onboarding/github/repo-routing", json={
            "map": {"repo1": bad_gid}})
        assert r.status_code == 404, (bad_gid, r.text)
    # empty map clears
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={"map": {}})
    assert r.status_code == 200, r.text
    assert _state(env.tc)["github_repo_graph_map"] == {}


def test_put_repo_routing_requires_owner_or_admin_and_refuses_restricted(env):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    body = {"map": {"repo1": alpha["graph_id"]}}
    # non-admin member session -> 403
    _add_member(env.db_path, env.org_id, "user-member", "member")
    env.current["org"] = _org_dict(env.org_id, key_id=None,
                                   session_user_id="user-member")
    r = env.tc.put("/v1/onboarding/github/repo-routing", json=body)
    assert r.status_code == 403, r.text
    # owner session -> 200
    _add_member(env.db_path, env.org_id, "user-owner", "owner")
    env.current["org"] = _org_dict(env.org_id, key_id=None,
                                   session_user_id="user-owner")
    r = env.tc.put("/v1/onboarding/github/repo-routing", json=body)
    assert r.status_code == 200, r.text
    # graph-bound machine key -> 403 GRAPH_SCOPED_TEAM_SURFACE
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-bound", legacy_full_access=False,
        scopes=["graphs:read", "graphs:write"],
        graph_id=alpha["graph_id"])
    r = env.tc.put("/v1/onboarding/github/repo-routing", json=body)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error_code"] == "GRAPH_SCOPED_TEAM_SURFACE"
    # restricted asymmetric key -> 403
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-restricted", legacy_full_access=False,
        scopes=["graphs:read"], read_scope_mode="selected",
        read_graph_ids=[alpha["graph_id"]])
    r = env.tc.put("/v1/onboarding/github/repo-routing", json=body)
    assert r.status_code == 403, r.text
    # non-admin scoped key lacking team:manage -> 403
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-ro", legacy_full_access=False,
        scopes=["graphs:read"])
    r = env.tc.put("/v1/onboarding/github/repo-routing", json=body)
    assert r.status_code == 403, r.text


# ── 2. Explicit graph target + credential permission ────────────────────


def test_index_explicit_graph_routes_writes_and_rejects_bad_targets(
        env, monkeypatch):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1), gh_issue(2)])
    r = _post(env.tc, json={"org": ORG, "repo": "repo1",
                            "graph_id": alpha["graph_id"]})
    assert r.status_code == 200, r.text
    body = _poll(env.tc, r.json()["job_id"])
    assert body["status"] == "completed", body
    assert body["events_minted"] == 2, body
    assert _graph_counts(env.db_path, graph_name=alpha["namespace"]) == (2, 2)
    assert _graph_counts(env.db_path, namespace=env.org_id) == (0, 0)
    state = _state(env.tc)
    assert f"{alpha['graph_id']}::acme/repo1" in state["github_index_cursor"]
    assert "acme/repo1" not in state["github_index_cursor"]
    # invalid explicit targets
    r = _post(env.tc, json={"org": ORG, "repo": "repo1",
                            "graph_id": "default"})
    assert r.status_code == 400, r.text
    _delete_graph(env.db_path, env.org_id, beta["graph_id"])
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": beta["graph_id"]})
    assert r.status_code == 404, r.text
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": "g_deadbeefdeadbeef"})
    assert r.status_code == 404, r.text


def test_index_credential_permission_checked_against_target(env, monkeypatch):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1)])
    # graph-bound key may index its own graph, never a sibling graph
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-bound", legacy_full_access=False,
        scopes=["graphs:read", "graphs:write"], graph_id=alpha["graph_id"])
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": alpha["graph_id"]})
    assert r.status_code == 200, r.text
    body = _poll(env.tc, r.json()["job_id"])
    assert body["status"] == "completed", body
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": beta["graph_id"]})
    assert r.status_code == 403, r.text
    # no explicit target / no routing map = default graph, NOT the bound one
    r = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r.status_code == 403, r.text
    # read-only key cannot write anywhere
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-ro", legacy_full_access=False,
        scopes=["graphs:read"], graph_id=alpha["graph_id"])
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": alpha["graph_id"]})
    assert r.status_code == 403, r.text
    # project write-narrowing to alpha permits alpha, denies beta
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import (
        can_write_graph, intersect_project_narrowing, normalize_credential_policy,
    )
    base = _org_dict(env.org_id)  # legacy full
    narrowed = intersect_project_narrowing(
        normalize_credential_policy(base),
        write_graph=alpha["graph_id"], write_graph_present=True)
    assert can_write_graph(narrowed, alpha["graph_id"])
    assert not can_write_graph(narrowed, beta["graph_id"])
    env.current["org"] = {**base, "_effective_policy": narrowed}
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": beta["graph_id"]})
    assert r.status_code == 403, r.text
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": alpha["graph_id"]})
    assert r.status_code == 200, r.text
    _poll(env.tc, r.json()["job_id"])


def test_index_job_status_guard_blocks_cross_graph_restricted_polling(
        env, monkeypatch):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1)])
    r = _post(env.tc, "/v1/index/github/re-poll",
              json={"repos": ["repo1"], "graph_id": beta["graph_id"]})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    # restricted key granted ONLY alpha cannot inspect beta's job status
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-alpha", legacy_full_access=False,
        scopes=["graphs:read"], graph_id=alpha["graph_id"])
    assert env.tc.get(f"/v1/index/github/{job_id}").status_code == 404
    # restricted unbound key with read grant on beta can inspect it
    env.current["org"] = _org_dict(
        env.org_id, key_id="k-beta-read", legacy_full_access=False,
        scopes=["graphs:read"], read_scope_mode="selected",
        read_graph_ids=[beta["graph_id"]])
    r_ok = env.tc.get(f"/v1/index/github/{job_id}")
    assert r_ok.status_code == 200, r_ok.text
    assert "routing_snapshot" not in r_ok.json(), r_ok.json()
    env.current["org"] = _org_dict(env.org_id)
    _poll(env.tc, job_id)


# ── 3. Routing map, cursor/pending/backfill isolation, remap safety ─────


def test_repo_routing_map_and_cursor_partition_isolation(env, monkeypatch):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    transport = _mock_github(
        monkeypatch, [gh_issue(1, updated_at="2026-07-19T12:00:00Z")])
    # default graph first -> legacy flat cursor
    r = _post(env.tc, json={"org": ORG, "repo": "repo1"})
    assert r.status_code == 200, r.text
    _poll(env.tc, r.json()["job_id"])
    state = _state(env.tc)
    assert state["github_index_cursor"]["acme/repo1"]["number"] == 1
    assert state["github_legacy_backfill_done"] is True
    assert _graph_counts(env.db_path, namespace=env.org_id)[0] >= 1
    # remap repo1 to beta: beta must NOT inherit default's completed cursor
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    assert r.status_code == 200, r.text
    n_queries_before = len(transport.issue_query_params())
    r = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r.status_code == 200, r.text
    body = _poll(env.tc, r.json()["job_id"])
    assert body["status"] == "completed", body
    beta_queries = transport.issue_query_params()[n_queries_before:]
    assert beta_queries and not any("since" in q for q in beta_queries), \
        "beta graph must start a FRESH walk (no inherited default cursor)"
    state = _state(env.tc)
    assert "acme/repo1" in state["github_index_cursor"]
    assert f"{beta['graph_id']}::acme/repo1" in state["github_index_cursor"]
    assert state["github_legacy_backfill_done_by_graph"].get(
        beta["graph_id"]) is True
    assert _graph_counts(env.db_path, graph_name=beta["namespace"])[0] >= 1
    # remap beta -> alpha: alpha must not inherit beta's or default's cursor
    env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": alpha["graph_id"]}})
    n2 = len(transport.issue_query_params())
    r = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r.status_code == 200, r.text
    _poll(env.tc, r.json()["job_id"])
    alpha_queries = transport.issue_query_params()[n2:]
    assert alpha_queries and not any("since" in q for q in alpha_queries)
    state = _state(env.tc)
    assert f"{alpha['graph_id']}::acme/repo1" in state["github_index_cursor"]
    assert state["github_legacy_backfill_done_by_graph"].get(
        alpha["graph_id"]) is True


def test_pending_analysis_queue_is_partitioned_per_graph(env, monkeypatch):
    from tortoise.hosted_api import _update_onboarding_state
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [])
    _update_onboarding_state(
        env.org_id, _echo=False,
        github_issues_analysis_enabled=False,
        github_issues_analysis_pending=[
            {"repo": "acme/repo1", "number": 1, "attempts": 0},
            {"repo": "acme/repo1", "number": 2, "attempts": 0,
             "graph_id": beta["graph_id"]},
        ])
    # default-target job must keep the beta-partition entry untouched
    r = _post(env.tc, json={"org": ORG, "repo": "repo1"})
    assert r.status_code == 200, r.text
    _poll(env.tc, r.json()["job_id"])
    pending = _state(env.tc)["github_issues_analysis_pending"]
    assert [(p["number"], p.get("graph_id")) for p in pending] == [
        (1, None), (2, beta["graph_id"])], pending
    # beta-target job must keep the default-partition entry untouched
    env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    r = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r.status_code == 200, r.text
    _poll(env.tc, r.json()["job_id"])
    pending = _state(env.tc)["github_issues_analysis_pending"]
    assert [(p["number"], p.get("graph_id")) for p in pending] == [
        (1, None), (2, beta["graph_id"])], pending


def test_run_indexing_binds_custom_tenant_and_relinks_exact_target(
        env, monkeypatch):
    import tortoise.hosted_api as ha
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1)])
    env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    tenant_calls = []
    orig_bind = ha._bind_record_tenant

    def _spy_bind(sdk, org):
        tenant_calls.append(dict(org))
        return orig_bind(sdk, org)

    monkeypatch.setattr(ha, "_bind_record_tenant", _spy_bind)
    relinks = []
    orig_relink = ha._relink_sessions_after_index

    def _spy_relink(org_id, **kwargs):
        relinks.append((org_id, kwargs.get("target")))
        return orig_relink(org_id, **kwargs)

    monkeypatch.setattr(ha, "_relink_sessions_after_index", _spy_relink)
    r = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r.status_code == 200, r.text
    body = _poll(env.tc, r.json()["job_id"])
    assert body["status"] == "completed", body
    assert any(c.get("graph_id") == beta["graph_id"] for c in tenant_calls), \
        f"custom target must bind its real graph id as record tenant: {tenant_calls}"
    assert relinks, "completion relink must run"
    _org, target = relinks[-1]
    assert target["graph_id"] == beta["graph_id"]
    assert target["namespace"] == beta["namespace"]
    assert target["is_default"] is False


def test_active_job_remap_cannot_redirect_and_selection_conflicts(
        env, monkeypatch):
    alpha = _make_graph(env.db_path, env.org_id, "Alpha")
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1)])
    env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    entered = threading.Event()
    release = threading.Event()
    orig_index = GitHubIndexer.index_repo

    async def _held(self, sdk, repo, *, cursor=None, on_progress=None):
        entered.set()
        await asyncio.to_thread(release.wait, 10)
        return await orig_index(self, sdk, repo, cursor=cursor,
                                on_progress=on_progress)

    monkeypatch.setattr(GitHubIndexer, "index_repo", _held)
    r1 = _post(env.tc, "/v1/index/github/re-poll", json={"repos": ["repo1"]})
    assert r1.status_code == 200, r1.text
    deadline = time.time() + 5
    while not entered.is_set() and time.time() < deadline:
        with suppress(Exception):
            env.tc.get("/v1/onboarding/state")
        time.sleep(0.02)
    assert entered.is_set(), "index walk was not entered"
    # remap while active
    rmap = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": alpha["graph_id"]}})
    assert rmap.status_code == 200, rmap.text
    # a new request for the remapped scope must be 409, not reused as beta's job
    r_conflict = _post(env.tc, "/v1/index/github/re-poll",
                       json={"repos": ["repo1"]})
    assert r_conflict.status_code == 409, r_conflict.text
    assert r_conflict.headers.get("retry-after")
    release.set()
    body = _poll(env.tc, r1.json()["job_id"])
    assert body["status"] == "completed", body
    # the active job wrote BETA (its snapshot), never ALPHA
    assert _graph_counts(env.db_path, graph_name=beta["namespace"])[0] >= 1
    assert _graph_counts(env.db_path, graph_name=alpha["namespace"]) == (0, 0)
    state = _state(env.tc)
    assert f"{beta['graph_id']}::acme/repo1" in state["github_index_cursor"]
    assert f"{alpha['graph_id']}::acme/repo1" not in state["github_index_cursor"]


def test_job_snapshot_prevents_enqueue_to_run_remap_redirect(env, monkeypatch):
    """#17408 review P1: a job created while the map was empty must keep its
    snapshot (default graph) even if a PUT adds a mapping before the detached
    _run_indexing task reads state."""
    import tortoise.hosted_api as ha
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    _mock_github(monkeypatch, [gh_issue(1)])
    job_id, _is_new = ha._start_index_job(
        env.org_id,
        selection={"repos": ["acme/repo1"], "graph_id": None,
                   "pairs": [["acme/repo1", ha._INDEX_DEFAULT_TARGET_REF]]},
        target_graphs=[{"graph_id": None, "is_default": True}],
        routing_snapshot={}, explicit_graph_id=None)
    # a remap lands between enqueue and the detached task's state read
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    assert r.status_code == 200, r.text
    asyncio.run(ha._run_indexing(job_id, env.org_id, ORG, ["repo1"]))
    body = _poll(env.tc, job_id)
    assert body["status"] == "completed", body
    assert _graph_counts(env.db_path, namespace=env.org_id)[0] >= 1
    assert _graph_counts(env.db_path, graph_name=beta["namespace"]) == (0, 0)
    state = _state(env.tc)
    assert "acme/repo1" in state["github_index_cursor"]
    assert f"{beta['graph_id']}::acme/repo1" not in state["github_index_cursor"]


def test_mcp_scope_helper_snapshots_routing_and_targets(env):
    import tortoise.hosted_api as ha
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    r = env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    assert r.status_code == 200, r.text
    scope = ha._mcp_prepare_github_index_scope(env.org_id, ORG, None)
    assert scope["routing_map"] == {"acme/repo1": beta["graph_id"]}
    job_id, is_new = ha._start_index_job_scoped(
        env.org_id, selection=scope["selection"],
        target_graphs=scope["target_graphs"],
        routing_snapshot=scope["routing_map"],
        explicit_graph_id=scope["explicit_graph_id"])
    assert is_new
    try:
        job = _INDEX_JOBS[job_id]
        assert job["routing_snapshot"] == {"acme/repo1": beta["graph_id"]}
        assert any(t["graph_id"] == beta["graph_id"]
                   for t in job["target_graphs"])
    finally:
        _INDEX_JOBS.pop(job_id, None)
        ha._INDEX_JOB_OWNERS.pop(job_id, None)


def test_connection_auto_index_honors_repo_routing_map(env, monkeypatch):
    import tortoise.hosted_api as ha
    from tortoise.hosted_api import _GITHUB_STATES
    beta = _make_graph(env.db_path, env.org_id, "Beta")
    env.tc.put("/v1/onboarding/github/repo-routing", json={
        "map": {"repo1": beta["graph_id"]}})
    _mock_github(monkeypatch, [gh_issue(1)])

    async def _fake_exchange(code):
        return "oauth-token"

    async def _fake_login(self):
        return ORG

    monkeypatch.setattr(ha, "_exchange_github_token", _fake_exchange)
    monkeypatch.setattr(GitHubIndexer, "current_login", _fake_login)
    _GITHUB_STATES["test-state-17319"] = {
        "org_id": env.org_id, "org": ORG, "created_at": time.time()}
    r = env.tc.get(
        "/v1/onboarding/github/callback?code=abc&state=test-state-17319",
        follow_redirects=False)
    assert r.status_code == 302, r.text
    jobs = [j for j in _INDEX_JOBS.values() if j.get("org_id") == env.org_id]
    assert jobs, "auto-index job must be enqueued"
    job_id = next(jid for jid, j in _INDEX_JOBS.items()
                  if j.get("org_id") == env.org_id)
    body = _poll(env.tc, job_id)
    assert body["status"] == "completed", body
    assert _graph_counts(env.db_path, graph_name=beta["namespace"])[0] >= 1
    assert _graph_counts(env.db_path, namespace=env.org_id) == (0, 0)
