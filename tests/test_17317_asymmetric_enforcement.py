"""Wave 2 (#17317): asymmetric enforcement, project narrowing, packs read, mint/rotate."""
from __future__ import annotations

import asyncio
import contextlib
import os

import pytest
from fastapi import HTTPException

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from pathlib import Path

from tortoise import mcp_auth
from tortoise.key_permissions import normalize_credential_policy
from tortoise.project_routing import (
    HEADER_ORG,
    HEADER_READ_GRAPHS,
    HEADER_WRITE_GRAPH,
    READ_GRAPHS_NONE,
    WRITE_GRAPH_NONE,
    ProjectRouting,
    parse_project_narrowing_headers,
    project_routing_headers,
)

ORG = "org_wave2"


def _row(gid, name, *, kind="custom", namespace=None, status="active",
         stable_id=None):
    row = {
        "graph_id": gid, "org_id": ORG, "name": name, "kind": kind,
        "namespace": namespace or f"org_{ORG}_{gid}", "status": status,
    }
    if stable_id is not None:
        row["stable_id"] = stable_id
    return row


DEFAULT_ROW = _row("default", "Default", kind="default",
                   namespace=f"org_{ORG}", stable_id="g_default")
G_A = _row("g_a", "Alpha")
G_B = _row("g_b", "Beta")
G_SECRET = _row("g_secret", "Secret")
ROWS = [DEFAULT_ROW, G_A, G_B, G_SECRET]


@contextlib.contextmanager
def _policy_context(*, org_id=ORG, graph_id=None, namespace=None,
                    cred_policy=None, effective_policy=None,
                    default_graph_id="g_default", scopes=None,
                    legacy_full=None, asymmetric=False):
    tokens = [
        mcp_auth._current_org_id.set(org_id),
        mcp_auth._current_graph_id.set(graph_id),
        mcp_auth._current_graph_namespace.set(namespace),
        mcp_auth._current_graph_is_default.set(None),
        mcp_auth._current_scopes.set(scopes),
        mcp_auth._current_legacy_full_access.set(legacy_full),
        mcp_auth._current_default_graph_id.set(default_graph_id),
        mcp_auth._current_cred_policy.set(cred_policy),
        mcp_auth._current_effective_policy.set(effective_policy),
        mcp_auth._current_read_scope_asymmetric.set(asymmetric),
        mcp_auth._current_cred_bound_graph_id.set(graph_id),
        mcp_auth._current_project_narrowed.set(False),
    ]
    try:
        yield
    finally:
        for var, tok in reversed(list(zip([
            mcp_auth._current_org_id, mcp_auth._current_graph_id,
            mcp_auth._current_graph_namespace, mcp_auth._current_graph_is_default,
            mcp_auth._current_scopes, mcp_auth._current_legacy_full_access,
            mcp_auth._current_default_graph_id, mcp_auth._current_cred_policy,
            mcp_auth._current_effective_policy,
            mcp_auth._current_read_scope_asymmetric,
            mcp_auth._current_cred_bound_graph_id,
            mcp_auth._current_project_narrowed,
        ], tokens, strict=True))):
            var.reset(tok)


def test_project_header_parser_roundtrip_and_fail_closed():
    routing = ProjectRouting(
        path=Path("."), org="o1", write_graph=None, write_graph_present=True,
        read_only=True, read_graphs=("g1", "g2"), read_graphs_present=True,
    )
    headers = project_routing_headers(routing)
    parsed = parse_project_narrowing_headers(headers)
    assert parsed.org == "o1"
    assert parsed.write_graph_present is True and parsed.write_graph is None
    assert parsed.read_graphs_present is True
    assert parsed.read_graphs == ("g1", "g2")

    # wildcard + explicit empty
    p2 = parse_project_narrowing_headers({
        HEADER_READ_GRAPHS: "*", HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE,
    })
    assert p2.read_graphs == ("*",) and p2.write_graph is None
    p3 = parse_project_narrowing_headers({HEADER_READ_GRAPHS: READ_GRAPHS_NONE})
    assert p3.read_graphs == ()
    # reserved/wildcard write value narrows to no writes (never widens)
    assert parse_project_narrowing_headers(
        {HEADER_WRITE_GRAPH: "*"}).write_graph is None


def test_project_narrowing_intersects_and_never_mutates_the_credential():
    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    headers = {
        HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE,
        HEADER_READ_GRAPHS: "g_a,g_b",
    }
    narrowed = mcp_auth.apply_project_narrowing_headers(
        policy, headers, org_id=ORG, rows=ROWS)
    assert narrowed.write_mode == "none"
    assert narrowed.read_mode == "selected"
    assert narrowed.read_graph_ids == frozenset({"g_a", "g_b"})
    # original immutable
    assert policy.write_mode == "all" and policy.read_mode == "all"

    # header cannot widen a restricted credential
    restricted = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": ["g_a"],
    })
    widened_attempt = mcp_auth.apply_project_narrowing_headers(
        restricted,
        {HEADER_WRITE_GRAPH: "g_b", HEADER_READ_GRAPHS: "g_b"},
        org_id=ORG, rows=ROWS)
    assert widened_attempt.write_mode == "none"
    assert widened_attempt.read_mode == "none"


def test_org_header_mismatch_fails_closed():
    policy = normalize_credential_policy({"org_id": ORG})
    with pytest.raises(mcp_auth.ProjectOrgMismatchError):
        mcp_auth.apply_project_narrowing_headers(
            policy, {HEADER_ORG: "someone_else"}, org_id=ORG)


def test_custom_bound_asymmetric_key_reads_default_switches_target(monkeypatch):
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: ROWS)
    monkeypatch.setattr(
        "tortoise.supabase_control.is_supabase_enabled", lambda: True)
    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": "g_a",
        "read_scope_mode": "selected", "read_graph_ids": ["g_default"],
    })
    with _policy_context(graph_id="g_a", namespace=G_A["namespace"],
                         cred_policy=policy, effective_policy=policy,
                         default_graph_id="g_default", asymmetric=True):
        plan = mcp_auth.plan_graph_target("default", writes=False)
        assert plan is not None and plan.get("stable_id") == "g_default"
        applied = mcp_auth.use_graph_target(plan)
        assert applied is not None
        assert mcp_auth._current_graph_id.get() == "g_default"
        assert mcp_auth._current_graph_namespace.get() == f"org_{ORG}"
        assert mcp_auth._current_graph_is_default.get() is True
        assert mcp_auth.record_tenant_for_graph(plan) == (ORG, "g_default")


def test_plan_graph_target_enforces_read_write_policy(monkeypatch):
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: ROWS)
    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": ["g_a"],
    })
    with _policy_context(cred_policy=policy, effective_policy=policy,
                         asymmetric=True):
        row = mcp_auth.plan_graph_target("g_a", writes=False)
        assert row is not None and row["graph_id"] == "g_a"
        with pytest.raises(mcp_auth.GraphTargetError) as excinfo:
            mcp_auth.plan_graph_target("g_b", writes=False)
        msg = str(excinfo.value)
        assert "g_b" in msg
        assert "g_secret" not in msg  # unreadable graph never disclosed
        with pytest.raises(mcp_auth.GraphTargetError):
            mcp_auth.plan_graph_target("g_a", writes=True)


def test_omitted_graph_read_only_selected_targets_default_sole_or_refuses(monkeypatch):
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: ROWS)
    rows_by_ids = {
        "default_granted": ["g_default"],
        "sole": ["g_b"],
        "multi": ["g_a", "g_b"],
        "exhausted": [],
    }
    for label, ids in rows_by_ids.items():
        policy = normalize_credential_policy({
            "key_id": "k", "legacy_full_access": False,
            "scopes": ["graphs:read"], "graph_id": None,
            "read_scope_mode": "selected", "read_graph_ids": ids,
        })
        with _policy_context(cred_policy=policy, effective_policy=policy,
                             asymmetric=True):
            if label == "default_granted":
                assert mcp_auth.plan_graph_target(None, writes=False) is None
            elif label == "sole":
                plan = mcp_auth.plan_graph_target(None, writes=False)
                assert plan is not None and plan["graph_id"] == "g_b"
            else:
                with pytest.raises(mcp_auth.GraphTargetError) as excinfo:
                    mcp_auth.plan_graph_target(None, writes=False)
                msg = str(excinfo.value)
                assert "g_secret" not in msg
                if label == "multi":
                    assert "g_a" in msg and "g_b" in msg


def test_policy_context_cleanup_roundtrip():
    with _policy_context(cred_policy=None, effective_policy=None):
        assert mcp_auth._current_org_id.get() == ORG
    assert mcp_auth._current_org_id.get() is None


# ── REST data-path policy enforcement ────────────────────────────────────


class _FakeRequest:
    def __init__(self, headers):
        self.headers = headers


def test_rest_project_headers_narrow_copy_without_mutating_original():
    from tortoise import hosted_api as ha

    org = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": True,
        "scopes": [], "graph_id": None,
    }
    req = _FakeRequest({HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE,
                        HEADER_READ_GRAPHS: "g_a"})
    out = asyncio.run(ha._apply_project_narrowing_to_org(org, req))
    assert out is not org
    assert "_effective_policy" not in org
    policy = ha._effective_policy_for_org(out)
    assert policy.write_mode == "none" and policy.read_mode == "selected"
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._apply_project_narrowing_to_org(
            org, _FakeRequest({HEADER_ORG: "other"})))
    assert excinfo.value.status_code == 403


def test_rest_exhausted_and_ungranted_default_refused_by_data_sdk():
    from tortoise import hosted_api as ha

    exhausted = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": [],
        "default_graph_id": "g_default",
    }
    with pytest.raises(HTTPException) as excinfo:
        ha._require_scope(exhausted, "graphs:read", "points")
    assert excinfo.value.status_code == 403
    with pytest.raises(HTTPException) as excinfo2:
        ha._data_sdk(exhausted)
    assert excinfo2.value.status_code == 403
    assert ha._data_graph_name(exhausted) is None

    granted = dict(exhausted, read_graph_ids=["g_default"])
    ha._require_scope(granted, "graphs:read", "points")  # does not raise
    assert ha._data_graph_name(granted) is not None
    # default not granted -> denied
    ungranted = dict(exhausted, read_graph_ids=["g_a"])
    with pytest.raises(HTTPException):
        ha._require_scope(ungranted, "graphs:read", "points")
    assert ha._data_graph_name(ungranted) is None
    # writes on an unbound selected credential are refused
    with pytest.raises(HTTPException):
        ha._require_scope(dict(exhausted, scopes=["graphs:read", "graphs:write"]),
                          "graphs:write", "points")


def test_rest_org_surface_rejects_asymmetric_unbound_but_allows_legacy_scoped():
    from tortoise import hosted_api as ha

    legacy_wide = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    ha._reject_graph_bound_org_surface(legacy_wide, "team overview")
    asym = dict(legacy_wide, read_scope_mode="selected")
    with pytest.raises(HTTPException) as excinfo:
        ha._reject_graph_bound_org_surface(asym, "team overview")
    assert excinfo.value.status_code == 403


# ── Pack read non-mutating path ───────────────────────────────────────────


def test_get_tenant_packs_ensure_false_does_not_write(tmp_path, monkeypatch):
    from tortoise.pack_state import _read_installs, get_tenant_packs
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("PACK_STATE_DISABLE_SELF_HEAL", raising=False)
    sdk = TortoiseSDK(db_path=str(tmp_path / "pures.db"),
                      namespace=f"test_pure_{os.urandom(4).hex()}")
    assert get_tenant_packs(sdk, ensure_self_heal=False) == []
    g = sdk._get_proj().g
    assert _read_installs(g) == []
    # default keeps the historical self-heal
    packs = get_tenant_packs(sdk)
    assert packs and _read_installs(g)


# ── MCP HTTP: header narrowing, discovery, maintenance refusal ───────────


def _mcp_test_client(tmp_path, monkeypatch, name):
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient

    from tortoise.mcp_server import create_http_app
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / f"{name}.db"))
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    reg = TortoiseSDK(db_path=str(tmp_path / f"{name}.db"),
                      namespace="registry")
    team = reg._org_create(name)
    default = next(r for r in reg.list_memory_graphs(team["id"])
                   if (r.get("kind") or "") == "default")
    g_a = reg._graph_create(team["id"], "Alpha", kind="custom")
    g_b = reg._graph_create(team["id"], "Beta", kind="custom")
    g_secret = reg._graph_create(team["id"], "Secret", kind="custom")
    app = create_http_app(allowed_origins=[], _registry_sdk=reg)

    @asynccontextmanager
    async def _lifespan(parent_app):
        async with app.lifespan(app):
            yield

    parent = Starlette(lifespan=_lifespan, routes=[Mount("/mcp", app=app)])
    tc = TestClient(parent)
    # The middleware's injected registry SDK is the fixture's store; the
    # process-global SDK factory resolves a different embedded path in tests.
    from tortoise import mcp_server as _ms
    all_rows = reg.list_memory_graphs(team["id"])

    class _ListSDK:
        def _list_graphs(self):
            return [r["namespace"] for r in all_rows]

    monkeypatch.setattr(mcp_auth, "_get_org_sdk", lambda: _ListSDK())
    monkeypatch.setattr(_ms, "_get_org_sdk", lambda: _ListSDK())
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows",
                        lambda org_id: reg.list_memory_graphs(org_id))
    return tc, reg, team, {"default": default, "a": g_a, "b": g_b,
                           "secret": g_secret}


def _mcp_call(tc, token, tool, args=None, headers=None):
    h = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if headers:
        h.update(headers)
    r = tc.post("/mcp", headers=h, json={
        "jsonrpc": "2.0", "method": "tools/call", "id": 1,
        "params": {"name": tool, "arguments": args or {}},
    })
    text = r.text
    body = None
    if text.startswith("event:") or "\ndata: " in text:
        for line in text.splitlines():
            if line.startswith("data: "):
                import json
                body = json.loads(line[6:])
                break
    else:
        try:
            body = r.json()
        except Exception:
            body = None
    return r, body


def _mcp_result_text(body):
    result = (body or {}).get("result") or {}
    return "".join(c.get("text", "") for c in result.get("content", [])
                   if isinstance(c, dict))


def test_mcp_project_org_mismatch_403_and_cached_dict_not_mutated(
        tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "hdr-mcp")
    key = reg._apikey_create(team["id"], "owner")["api_key"]
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_read_tool",
                            {"name": "graph_overview", "arguments": {"section": "graphs"}},
                            {HEADER_ORG: "wrong-org"})
        assert r.status_code == 403, r.text
        assert "PROJECT_ORG_MISMATCH" in r.text or "PROJECT_ORG_MISMATCH" in str(body)
        r, body = _mcp_call(tc, key, "tortoise_read_tool",
                            {"name": "graph_overview", "arguments": {"section": "graphs"}},
                            {HEADER_READ_GRAPHS: gs["a"]["graph_id"]})
        assert r.status_code == 200, r.text
        text = _mcp_result_text(body)
        assert gs["a"]["namespace"] in text, text
        assert gs["b"]["namespace"] not in text, text
        r, body = _mcp_call(tc, key, "tortoise_read_tool",
                            {"name": "graph_overview", "arguments": {"section": "graphs"}})
        assert r.status_code == 200, r.text
        text = _mcp_result_text(body)
        assert gs["a"]["namespace"] in text and gs["b"]["namespace"] in text, text


def test_mcp_header_write_none_disables_writes(tmp_path, monkeypatch):
    tc, reg, team, _gs = _mcp_test_client(tmp_path, monkeypatch, "wnone-mcp")
    key = reg._apikey_create(team["id"], "owner")["api_key"]
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_write_tool",
                            {"name": "create_entity",
                             "arguments": {"type": "point", "name": "blocked by header"}},
                            {HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE})
        assert r.status_code == 200, r.text
        result = (body or {}).get("result") or {}
        assert result.get("isError") is True, body
        assert "disabled" in _mcp_result_text(body).lower()


def test_mcp_asymmetric_discovery_hides_unreadable_and_hint_does_not_leak(
        tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "asym-mcp")
    key = reg._apikey_create(
        team["id"], "asym", scopes=["graphs:read"],
        read_scope_mode="selected",
        read_graph_ids=[gs["a"]["graph_id"]])["api_key"]
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_read_tool",
                            {"name": "graph_overview", "arguments": {"section": "graphs"}})
        assert r.status_code == 200, r.text
        text = _mcp_result_text(body)
        assert gs["a"]["namespace"] in text, text
        assert gs["secret"]["namespace"] not in text, text
        r, body = _mcp_call(tc, key, "tortoise_search",
                            {"query": "x", "graph": gs["b"]["graph_id"]})
        assert r.status_code == 200, r.text
        text = _mcp_result_text(body)
        assert "g_secret" not in text and gs["secret"]["namespace"] not in text, text


@pytest.mark.parametrize("write_only", [False, True])
def test_mcp_graph_bound_metadata_uses_discovery_grant(tmp_path, monkeypatch, write_only):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "metadata-mcp")
    graph = gs["a"]
    key = reg._apikey_create(
        team["id"], "bound", graph_id=graph["graph_id"],
        scopes=["graphs:read", "graphs:write"],
    )["api_key"]
    headers = {HEADER_READ_GRAPHS: "__none__"} if write_only else {}
    args = {"name": "graph_overview", "arguments": {"section": "graph_metadata"}}
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_read_tool", args, headers)
        assert r.status_code == 200, r.text
        assert body["result"]["structuredContent"] == {"graphs": [
            {"name": "Alpha", "id": graph["graph_id"], "namespace": graph["namespace"]},
        ]}

        def unavailable(_org_id):
            raise RuntimeError("control plane unavailable")

        monkeypatch.setattr(mcp_auth, "reachable_graph_rows", unavailable)
        r, body = _mcp_call(tc, key, "tortoise_read_tool", args, headers)
        assert r.status_code == 200, r.text
        assert body["result"]["structuredContent"] == {"graphs": []}


def test_mcp_restricted_key_rejected_on_org_surface(tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "asym-org")
    key = reg._apikey_create(
        team["id"], "asym", scopes=["graphs:read", "graphs:write"],
        read_scope_mode="selected",
        read_graph_ids=[gs["a"]["graph_id"]])["api_key"]
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_admin_tool",
                            {"name": "configure_workspace_source",
                             "arguments": {"source": "github", "action": "list"}})
        assert r.status_code == 200, r.text
        result = (body or {}).get("result") or {}
        assert result.get("isError") is True, body


# ── REST pack read policy / non-mutating viewer ───────────────────────────


def test_graph_packs_read_nonce_heal_and_policy(monkeypatch):
    from tortoise import hosted_api as ha

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    calls = []

    def _view_for(ns):
        calls.append(ns)
        return ({"revision": 0, "configured": False, "namespaces": None}, [])

    orig_view_for = ha._graph_packs_view_for
    captured = {}

    def _fake_view(gsdk, *, ensure_self_heal=True):
        captured["ensure"] = ensure_self_heal
        return ({"revision": 0, "configured": False, "namespaces": None}, [])

    monkeypatch.setattr(ha, "_graph_packs_view", _fake_view)
    monkeypatch.setattr(ha, "_make_sdk", lambda graph_name=None: object())
    orig_view_for("ns")
    assert captured.get("ensure") is False

    monkeypatch.setattr(ha, "_graph_packs_view_for", _view_for)
    granted = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": [G_A["graph_id"]],
    }
    payload = asyncio.run(ha._graph_packs_read(
        G_A["graph_id"], ORG, granted))
    assert payload["graph_id"] == G_A["graph_id"]
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._graph_packs_read(
            G_SECRET["graph_id"], ORG, granted))
    assert excinfo.value.status_code == 403
    exhausted = dict(granted, read_graph_ids=[])
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha._graph_packs_read("default", ORG, exhausted))
    assert excinfo2.value.status_code == 403


# ── Mint validation + containment ─────────────────────────────────────────


def test_mint_validation_matrix_rejects_before_any_write(monkeypatch):
    from fastapi.testclient import TestClient

    from tortoise import hosted_api as ha

    called = {"mint": 0}
    monkeypatch.setattr(ha, "_mint_key", lambda *a, **k: (
        called.__setitem__("mint", called["mint"] + 1) or {}))

    def _graph_missing(org_id, gid):
        raise HTTPException(status_code=404, detail="Unknown graph")

    monkeypatch.setattr(ha, "_ensure_graph_exists", _graph_missing)
    org = {"org_id": ORG, "key_id": None, "legacy_full_access": True,
           "scopes": [], "graph_id": None, "tier": "pro"}
    ha.app.dependency_overrides[ha.get_current_org_session] = lambda: org
    try:
        tc = TestClient(ha.app)
        bad_bodies = [
            {"graph_id": None, "scopes": ["graphs:read", "graphs:write"],
             "read_scope_mode": "selected", "read_graph_ids": []},
            {"scopes": ["keys:manage"], "read_scope_mode": "selected",
             "read_graph_ids": []},
            {"scopes": ["graphs:read"], "read_scope_mode": "legacy",
             "read_graph_ids": ["g_a"]},
            {"scopes": ["graphs:read"], "read_scope_mode": "selected",
             "read_graph_ids": ["default"]},
            {"scopes": ["graphs:read"], "read_scope_mode": "selected",
             "read_graph_ids": [f"g_{i}" for i in range(51)]},
        ]
        for body in bad_bodies:
            r = tc.post("/v1/team/keys", json=body)
            assert r.status_code == 422, (body, r.status_code, r.text)
        r = tc.post("/v1/team/keys", json={
            "scopes": ["graphs:read"], "read_scope_mode": "selected",
            "read_graph_ids": ["g_missing"],
        })
        assert r.status_code == 404, r.text
        assert called["mint"] == 0
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_session, None)


def test_mint_child_within_issuer_rotation_and_empty_child(monkeypatch):
    from tortoise import hosted_api as ha

    issuer_policy = normalize_credential_policy({
        "key_id": "issuer", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": "g_a",
        "read_scope_mode": "selected", "read_graph_ids": ["g_b"],
    })
    with pytest.raises(HTTPException) as excinfo:
        ha._assert_child_within_issuer(
            issuer_policy, graph_id="g_a",
            scopes=["graphs:read", "graphs:write"],
            read_scope_mode="selected", read_graph_ids=["g_secret"],
            delegation_depth=0)
    assert excinfo.value.status_code == 403
    with pytest.raises(HTTPException):
        ha._assert_child_within_issuer(
            issuer_policy, graph_id="g_c",
            scopes=["graphs:read", "graphs:write"],
            read_scope_mode="legacy", read_graph_ids=[], delegation_depth=0)
    ha._assert_child_within_issuer(
        issuer_policy, graph_id="g_a", scopes=["graphs:read"],
        read_scope_mode="selected", read_graph_ids=["g_b"],
        delegation_depth=0)
    org = {
        "org_id": ORG, "key_id": "issuer", "legacy_full_access": False,
        "scopes": ["keys:manage", "graphs:read"], "graph_id": "g_a",
        "read_scope_mode": "selected", "read_graph_ids": ["g_b"],
    }
    pol = ha._effective_policy_for_org(org)
    gid, scopes, mode, ids = ha._constrain_default_child_scope(org, pol)
    assert gid == "g_a" and mode == "selected" and ids == ["g_b"]
    ha._assert_child_within_issuer(
        pol, graph_id=gid, scopes=scopes, read_scope_mode=mode,
        read_graph_ids=ids, delegation_depth=0)


def test_mint_key_supabase_asymmetric_uses_v2_rpc(monkeypatch):
    import tortoise.supabase_control as sc
    from tests.fake_control_plane import FakeControlPlane
    from tortoise import hosted_api as ha

    org_id = "team-wave2"
    fake = FakeControlPlane({
        "api_keys": [],
        "organizations": [{
            "id": org_id, "name": "Wave2", "tier": "pro",
            "max_users": 10, "max_graphs": 10, "graph_size_cap": 100000,
            "max_api_keys": None,
        }],
        "graphs": [
            {"id": "g_primary", "org_id": org_id, "name": "P",
             "kind": "custom", "namespace": "ns_p", "status": "active"},
            {"id": "g_extra", "org_id": org_id, "name": "E",
             "kind": "custom", "namespace": "ns_e", "status": "active"},
        ],
    })
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(ha, "_acl_user_create_hook", lambda *a, **k: None)
    minted = ha._mint_key(
        org_id, graph_id="g_primary",
        scopes=["graphs:read", "graphs:write"],
        read_scope_mode="selected", read_graph_ids=["g_extra"],
    )
    fn, payload = fake.rpc_calls[-1]
    assert fn == "provision_api_key_v2", fn
    assert payload["p_read_scope_mode"] == "selected"
    assert payload["p_read_graph_ids"] == ["g_extra"]
    assert minted["read_scope_mode"] == "selected"
    assert minted["read_graph_ids"] == ["g_extra"]


def test_create_api_key_endpoint_echoes_read_scope_fields(monkeypatch):
    from fastapi.testclient import TestClient

    from tortoise import hosted_api as ha

    monkeypatch.setattr(ha, "_ensure_graph_exists", lambda *a, **k: None)
    monkeypatch.setattr(ha, "_mint_key", lambda *a, **k: {
        "id": "kid", "key_plaintext": "tk_" + "a" * 32,
        "key_prefix": "tk_aaaaaaaa", "created_at": "2026-12-25T00:00:00Z",
        "expires_at": None, "graph_id": "g_primary",
        "scopes": ["graphs:read", "graphs:write"],
        "delegation_depth": None, "read_scope_mode": "selected",
        "read_graph_ids": ["g_extra"],
    })
    for name in ("_key_created_analytics", "_abuse_evaluate_keys",
                 "_async_audit"):
        async def _noop(*a, **k):
            return None
        monkeypatch.setattr(ha, name, _noop)
    org = {"org_id": ORG, "key_id": None, "legacy_full_access": True,
           "scopes": [], "graph_id": None, "tier": "pro"}
    ha.app.dependency_overrides[ha.get_current_org_session] = lambda: org
    try:
        tc = TestClient(ha.app)
        r = tc.post("/v1/team/keys", json={
            "graph_id": "g_primary",
            "scopes": ["graphs:read", "graphs:write"],
            "read_scope_mode": "selected",
            "read_graph_ids": ["g_extra"],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["read_scope_mode"] == "selected", body
        assert body["read_graph_ids"] == ["g_extra"], body
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_session, None)


def test_mint_graph_key_enforces_child_within_issuer():
    from tortoise import hosted_api as ha

    captured = {}
    orig = ha._mint_key

    def _fake_mint(*a, **k):
        captured["called"] = True
        return {"id": "k"}

    ha._mint_key = _fake_mint
    try:
        issuer_graph_bound = {
            "org_id": ORG, "key_id": "issuer", "legacy_full_access": False,
            "scopes": ["graphs:create", "graphs:read", "graphs:write"],
            "graph_id": "g_a",
            "read_scope_mode": "selected", "read_graph_ids": ["g_b"],
        }
        with pytest.raises(HTTPException) as excinfo:
            ha._mint_graph_key(ORG, "g_new", ["graphs:read"], None,
                               issuer_org=issuer_graph_bound)
        assert excinfo.value.status_code == 403
        assert "called" not in captured
        # legacy unbound graphs:create capability still provisions its new graph
        legacy_create = {
            "org_id": ORG, "key_id": "issuer", "legacy_full_access": False,
            "scopes": ["graphs:create"], "graph_id": None,
            "read_scope_mode": "legacy", "read_graph_ids": [],
        }
        ha._mint_graph_key(ORG, "g_new", ["graphs:read"], None,
                           issuer_org=legacy_create)
        assert captured.get("called") is True
    finally:
        ha._mint_key = orig


def test_mint_key_registry_passes_read_scope_fields(monkeypatch):
    import tortoise.supabase_control as sc
    from tortoise import hosted_api as ha

    seen = {}

    class _FakeRegistrySDK:
        def _apikey_create(self, org_id, created_by, **kw):
            seen.update(kw)
            return {"id": "kid", "api_key": "tk_" + "b" * 32,
                    "key_prefix": "tk_bbbbbbbb"}

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: _FakeRegistrySDK())
    monkeypatch.setattr(ha, "_org_node_sync_limits", lambda org_id: {})
    monkeypatch.setattr(ha, "_acl_user_create_hook", lambda *a, **k: None)
    minted = ha._mint_key(
        ORG, graph_id="g_a", scopes=["graphs:read", "graphs:write"],
        read_scope_mode="selected", read_graph_ids=["g_b"],
    )
    assert seen["read_scope_mode"] == "selected", seen
    assert seen["read_graph_ids"] == ["g_b"], seen
    assert minted["read_scope_mode"] == "selected"
    assert minted["read_graph_ids"] == ["g_b"]


# ── Review follow-ups: REST admin policy, ingest target, session packs, Spaces ──


def test_rest_graph_admin_patch_enforces_effective_policy():
    from tortoise import hosted_api as ha

    # Project-narrowed write-none session/key cannot PATCH a graph.
    narrowed = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": True,
        "scopes": [], "graph_id": None,
        "_effective_policy": normalize_credential_policy({
            "key_id": "k", "legacy_full_access": True, "scopes": [],
            "graph_id": None,
        }),
    }
    from tortoise.key_permissions import intersect_project_narrowing
    narrowed["_effective_policy"] = intersect_project_narrowing(
        narrowed["_effective_policy"], write_graph=None,
        write_graph_present=True)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            narrowed, ORG, G_A["graph_id"]))
    assert excinfo.value.status_code == 403

    # A graph-bound owner-minted manager with only graphs:read is read-only.
    readonly = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["team:manage", "graphs:read"], "graph_id": G_A["graph_id"],
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            readonly, ORG, G_B["graph_id"]))
    assert excinfo2.value.status_code == 403
    with pytest.raises(HTTPException):
        asyncio.run(ha._enforce_graph_admin_target_policy(
            readonly, ORG, G_A["graph_id"]))

    # An asymmetric write grant is confined to its primary graph.
    asym = dict(readonly, scopes=["team:manage", "graphs:read", "graphs:write"],
                read_scope_mode="selected", read_graph_ids=[])
    asyncio.run(ha._enforce_graph_admin_target_policy(asym, ORG, G_A["graph_id"]))
    with pytest.raises(HTTPException):
        asyncio.run(ha._enforce_graph_admin_target_policy(
            asym, ORG, G_B["graph_id"]))

    # Legacy unbound team:manage retains its C6 org-wide management capability.
    legacy_mgr = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["team:manage"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    asyncio.run(ha._enforce_graph_admin_target_policy(
        legacy_mgr, ORG, G_A["graph_id"]))


def test_ingest_route_defers_target_check_until_graph_resolution(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    org = {
        "org_id": ORG, "key_id": None, "legacy_full_access": True,
        "scopes": [], "graph_id": None, "default_graph_id": G_B["graph_id"],
    }
    org["_effective_policy"] = intersect_project_narrowing(
        ha._effective_policy_for_org(org), write_graph=G_A["graph_id"],
        write_graph_present=True)
    # Without deferral the default target is denied before the path is read.
    with pytest.raises(HTTPException):
        ha._require_scope(org, "graphs:write", "ingest")
    # The graph-addressed route defers and validates the resolved target.
    ha._require_scope(org, "graphs:write", "ingest", skip_policy_target=True)

    async def _row(_org_id, graph_id):
        if graph_id == G_A["graph_id"]:
            return {"id": G_A["graph_id"], "namespace": G_A["namespace"]}
        return {"id": G_B["graph_id"], "namespace": G_B["namespace"]}

    monkeypatch.setattr(ha, "_ingest_target_row", _row)
    real_id, ns = asyncio.run(ha._resolve_ingest_target(
        ORG, G_A["graph_id"], org))
    assert real_id == G_A["graph_id"] and ns == G_A["namespace"]
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._resolve_ingest_target(ORG, G_B["graph_id"], org))
    assert excinfo.value.status_code == 403


def test_graph_packs_read_enforces_session_project_narrowing(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    async def _membership(_user, _org):
        return {"role": "owner"}

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_membership_org", _membership)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    monkeypatch.setattr(ha, "_graph_packs_view_for", lambda ns: (
        {"revision": 0, "configured": False, "namespaces": None}, []))

    base = {
        "org_id": ORG, "key_id": None, "session_user_id": "user-1",
        "legacy_full_access": True, "scopes": [], "graph_id": None,
    }
    base["_effective_policy"] = intersect_project_narrowing(
        ha._effective_policy_for_org(base),
        read_graphs=(G_A["graph_id"],), read_graphs_present=True)
    assert asyncio.run(ha._graph_packs_read(
        G_A["graph_id"], ORG, base))["graph_id"] == G_A["graph_id"]
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._graph_packs_read(G_B["graph_id"], ORG, base))
    assert excinfo.value.status_code == 403


def test_sense_making_custom_graph_uses_namespace_seam_and_policy(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise import sense_making_routes as smr

    seen = []

    async def _fake_ns(org_id, graph_id):
        seen.append(graph_id)
        namespaces = {G_A["graph_id"]: G_A["namespace"],
                      G_B["graph_id"]: G_B["namespace"]}
        return namespaces.get(graph_id)

    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _fake_ns)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)

    org = {
        "org_id": ORG, "key_id": None, "legacy_full_access": True,
        "scopes": [], "graph_id": None,
    }
    scoped, _, _ = asyncio.run(smr._authorize_workspace_access(
        org, "read", "sense", graph_id=G_A["graph_id"]))
    assert seen == [G_A["graph_id"]]
    assert scoped["graph_id"] == G_A["graph_id"]
    assert scoped["graph_namespace"] == G_A["namespace"]

    # A narrowed readable grant denies an unreadable custom target with no 404 oracle.
    from tortoise.key_permissions import intersect_project_narrowing
    narrowed = dict(org)
    narrowed["_effective_policy"] = intersect_project_narrowing(
        ha._effective_policy_for_org(org),
        read_graphs=(G_A["graph_id"],), read_graphs_present=True)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(smr._authorize_workspace_access(
            narrowed, "read", "sense", graph_id=G_B["graph_id"]))
    assert excinfo.value.status_code == 403


def test_sense_making_visibility_switch_replaces_disjoint_graph_ids():
    from tortoise import ep_visibility as epv
    from tortoise import sense_making_routes as smr

    prev = epv.get_ep_visibility_resolver()

    def _resolver(ctx):
        return (frozenset({"a1"}) if ctx.get("graph_id") == G_A["graph_id"]
                else frozenset({"d1"}))

    epv.set_ep_visibility_resolver(_resolver)
    try:
        pre_ctx = {
            "surface": "http", "authenticated": True, "org_id": ORG,
            "graph_id": "g_default", "graph_namespace": f"org_{ORG}",
        }
        with epv._request_ep_visibility_frame(
                pre_ctx, pre_resolved=frozenset({"d1"})):
            assert epv.current_ep_visibility_scope() == frozenset({"d1"})
            scoped = {
                "org_id": ORG, "graph_id": G_A["graph_id"],
                "graph_namespace": G_A["namespace"],
            }
            with smr._visibility_scope_for_switch(scoped):
                assert epv.current_ep_visibility_scope() == frozenset({"a1"})
            assert epv.current_ep_visibility_scope() == frozenset({"d1"})
    finally:
        epv.set_ep_visibility_resolver(prev)


# ── Second review follow-ups ──────────────────────────────────────────────


def test_plan_explicit_default_unrestricted_skips_control_plane(monkeypatch):
    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": True, "scopes": [],
        "graph_id": None, "read_scope_mode": "legacy", "read_graph_ids": [],
    })

    def _boom(_org_id):
        raise RuntimeError("control plane degraded")

    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", _boom)
    with _policy_context(cred_policy=policy, effective_policy=policy,
                         graph_id=None):
        assert mcp_auth.plan_graph_target("default", writes=False) is None
        assert mcp_auth.plan_graph_target("default", writes=True) is None


def test_rest_graph_admin_policy_blocks_bound_manager_sibling_and_packs_put(
        monkeypatch):
    from tortoise import hosted_api as ha

    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    bound_manager = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["team:manage", "graphs:write"], "graph_id": G_A["graph_id"],
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            bound_manager, ORG, G_B["graph_id"]))
    assert excinfo.value.status_code == 403
    # C6 capture-recovery exception: the workspace default remains reachable.
    asyncio.run(ha._enforce_graph_admin_target_policy(
        bound_manager, ORG, "default"))

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    async def _membership(_user, _org):
        return {"role": "owner"}

    async def _ns(_org_id, _gid):
        return G_A["namespace"]

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_membership_org", _membership)
    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _ns)
    narrowed = {
        "org_id": ORG, "key_id": None, "session_user_id": "user-1",
        "legacy_full_access": True, "scopes": [], "graph_id": None,
    }
    from tortoise.key_permissions import intersect_project_narrowing
    narrowed["_effective_policy"] = intersect_project_narrowing(
        ha._effective_policy_for_org(narrowed), write_graph=None,
        write_graph_present=True)
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha._apply_graph_packs_put(
            G_A["graph_id"], ha.GraphPacksPut(packs=[], expected_revision=0),
            ORG, narrowed, object()))
    assert excinfo2.value.status_code == 403


def test_graph_packs_read_allows_unrestricted_default_row_without_real_id(
        monkeypatch):
    from tortoise import hosted_api as ha

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)

    async def _degraded_target(_org_id, _gid):
        return (f"org_{ORG}", None)

    monkeypatch.setattr(ha, "_resolve_graph_data_target", _degraded_target)
    monkeypatch.setattr(ha, "_graph_packs_view_for", lambda ns: (
        {"revision": 0, "configured": False, "namespaces": None}, []))
    unrestricted = {
        "org_id": ORG, "key_id": None, "legacy_full_access": True,
        "scopes": [], "graph_id": None,
    }
    payload = asyncio.run(ha._graph_packs_read("default", ORG, unrestricted))
    assert payload["graph_id"] == "default"


def test_provision_graph_rolls_back_on_post_insert_http_refusal(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise import supabase_control as sc

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: object())
    monkeypatch.setattr(sc, "insert_graph", lambda cp, row: None)
    monkeypatch.setattr(ha, "_make_sdk", lambda **_kw: object())
    monkeypatch.setattr(
        ha, "_org_limits_from_node",
        lambda org: {"org_id": org["id"], "tier": "pro", "max_graphs": None})

    def _mint_refusal(*_a, **_kw):
        raise HTTPException(status_code=403, detail="child exceeds issuer")

    monkeypatch.setattr(ha, "_mint_graph_key", _mint_refusal)
    rolled = []
    revoked = []
    monkeypatch.setattr(ha, "_rollback_graph",
                        lambda org_id, graph: rolled.append((org_id, graph)))
    monkeypatch.setattr(ha, "_revoke_graph_keys",
                        lambda org_id, gid: revoked.append((org_id, gid)))
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._provision_graph(
            {"id": ORG, "tier": "pro", "max_graphs": None},
            "graph-fail", None, None))
    assert excinfo.value.status_code == 403
    assert len(rolled) == 1, rolled
    assert revoked and revoked[0][0] == ORG, revoked


def test_mcp_recording_bound_manager_sibling_graph_denied(tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "bound-mgr-mcp")
    key = reg._apikey_create(
        team["id"], "bound-mgr", scopes=["team:manage", "graphs:write"],
        graph_id=gs["a"]["graph_id"])["api_key"]
    with tc:
        r, body = _mcp_call(tc, key, "tortoise_admin_tool", {
            "name": "configure_workspace_source",
            "arguments": {"source": "recording", "action": "set_recording",
                          "recording": True, "graph_id": gs["b"]["graph_id"]}})
        assert r.status_code == 200, r.text
        result = (body or {}).get("result") or {}
        assert result.get("isError") is True, body


# ── Third review follow-ups ──────────────────────────────────────────────


def test_rest_bound_manager_default_exception_honors_project_narrowing():
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    ctx = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["team:manage", "graphs:write"], "graph_id": G_A["graph_id"],
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    policy = intersect_project_narrowing(
        ha._effective_policy_for_org(ctx), write_graph=None,
        write_graph_present=True)
    narrowed = dict(ctx, _effective_policy=policy)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            narrowed, ORG, "default"))
    assert excinfo.value.status_code == 403


def test_mcp_unbound_manager_header_write_graph_denies_default_recording(
        tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "hdr-mgr-mcp")
    key = reg._apikey_create(
        team["id"], "mgr", scopes=["team:manage", "graphs:write"])["api_key"]
    with tc:
        r, body = _mcp_call(
            tc, key, "tortoise_admin_tool",
            {"name": "configure_workspace_source",
             "arguments": {"source": "recording", "action": "set_recording",
                           "recording": True, "graph_id": "default"}},
            {HEADER_WRITE_GRAPH: gs["b"]["graph_id"]})
        assert r.status_code == 200, r.text
        result = (body or {}).get("result") or {}
        assert result.get("isError") is True, body


def test_mcp_discovery_lists_multiple_restricted_read_graphs_and_write_only(
        tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "disc-mcp")
    multi = reg._apikey_create(
        team["id"], "multi", scopes=["graphs:read"],
        read_scope_mode="selected",
        read_graph_ids=[gs["a"]["graph_id"], gs["b"]["graph_id"]])["api_key"]
    owner = reg._apikey_create(team["id"], "owner")["api_key"]
    with tc:
        r, body = _mcp_call(tc, multi, "tortoise_read_tool",
                      {"name": "graph_overview", "arguments": {"section": "graphs"}})
        assert r.status_code == 200, r.text
        text = _mcp_result_text(body)
        assert gs["a"]["namespace"] in text, text
        assert gs["b"]["namespace"] in text, text
        assert gs["secret"]["namespace"] not in text, text
        assert f'"{gs["default"]["namespace"]}"' not in text, text

        r2, body2 = _mcp_call(tc, multi, "tortoise_read_tool",
                              {"name": "graph_overview", "arguments": {"section": "graphs"}})
        assert r2.status_code == 200, r2.text
        text2 = _mcp_result_text(body2)
        assert gs["a"]["namespace"] in text2 and gs["b"]["namespace"] in text2, text2
        assert gs["secret"]["namespace"] not in text2, text2

        r3, body3 = _mcp_call(tc, owner, "tortoise_read_tool",
                      {"name": "graph_overview", "arguments": {"section": "graphs"}},
                              {HEADER_READ_GRAPHS: READ_GRAPHS_NONE})
        assert r3.status_code == 200, r3.text
        text3 = _mcp_result_text(body3)
        assert gs["a"]["namespace"] in text3 and gs["secret"]["namespace"] in text3, text3
        r4, body4 = _mcp_call(
            tc, owner, "tortoise_read_tool",
            {"name": "graph_overview", "arguments": {"section": "graphs"}},
            {HEADER_READ_GRAPHS: READ_GRAPHS_NONE})
        assert r4.status_code == 200, r4.text
        text4 = _mcp_result_text(body4)
        assert gs["a"]["namespace"] in text4 and gs["secret"]["namespace"] in text4, text4


# ── Fourth review follow-ups ──────────────────────────────────────────────


def test_project_write_header_equal_to_bound_policy_still_narrows():
    from tortoise import hosted_api as ha

    org = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["team:manage", "graphs:write"], "graph_id": G_A["graph_id"],
        "read_scope_mode": "legacy", "read_graph_ids": [],
    }
    req = _FakeRequest({HEADER_WRITE_GRAPH: G_A["graph_id"]})
    out = asyncio.run(ha._apply_project_narrowing_to_org(org, req))
    assert out is not org and out.get("_project_narrowed") is True
    assert out.get("_effective_policy") is not None
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            out, ORG, "default"))
    assert excinfo.value.status_code == 403


def test_mcp_bound_manager_header_write_bound_graph_denies_default(
        tmp_path, monkeypatch):
    tc, reg, team, gs = _mcp_test_client(tmp_path, monkeypatch, "hdr-bound-mcp")
    key = reg._apikey_create(
        team["id"], "bound-mgr", scopes=["team:manage", "graphs:write"],
        graph_id=gs["a"]["graph_id"])["api_key"]
    with tc:
        r, body = _mcp_call(
            tc, key, "tortoise_admin_tool",
            {"name": "configure_workspace_source",
             "arguments": {"source": "recording", "action": "set_recording",
                           "recording": True, "graph_id": "default"}},
            {HEADER_WRITE_GRAPH: gs["a"]["graph_id"]})
        assert r.status_code == 200, r.text
        result = (body or {}).get("result") or {}
        assert result.get("isError") is True, body
        # No project header: the documented C6 default-recovery exception stays.
        r2, body2 = _mcp_call(
            tc, key, "tortoise_admin_tool",
            {"name": "configure_workspace_source",
             "arguments": {"source": "recording", "action": "set_recording",
                           "recording": True, "graph_id": "default"}})
        assert r2.status_code == 200, r2.text
        result2 = (body2 or {}).get("result") or {}
        assert result2.get("isError") is not True, body2


def test_sense_making_bound_key_reads_asymmetric_secondary_grant(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise import sense_making_routes as smr

    async def _fake_ns(org_id, graph_id):
        for row in ROWS:
            if graph_id in (row.get("graph_id"), row.get("stable_id")):
                return row["namespace"]
        return None

    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _fake_ns)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    org = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": G_A["graph_id"],
        "graph_namespace": G_A["namespace"],
        "read_scope_mode": "selected",
        "read_graph_ids": [G_A["graph_id"], G_B["graph_id"]],
    }
    scoped, _, _ = asyncio.run(smr._authorize_workspace_access(
        org, "read", "sense", graph_id=G_B["graph_id"]))
    assert scoped["graph_id"] == G_B["graph_id"]
    assert scoped["graph_namespace"] == G_B["namespace"]
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(smr._authorize_workspace_access(
            org, "read", "sense", graph_id=G_SECRET["graph_id"]))
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error_code"] == "GRAPH_SCOPE_LOCKED"


def test_graph_packs_read_bound_key_allows_asymmetric_secondary_grant(
        monkeypatch):
    from tortoise import hosted_api as ha

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_registry_graph_list", lambda _org: ROWS)
    monkeypatch.setattr(ha, "_graph_packs_view_for", lambda ns: (
        {"revision": 0, "configured": False, "namespaces": None}, []))
    bound = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": G_A["graph_id"],
        "graph_namespace": G_A["namespace"],
        "read_scope_mode": "selected",
        "read_graph_ids": [G_A["graph_id"], G_B["graph_id"]],
    }
    payload = asyncio.run(ha._graph_packs_read(
        G_B["graph_id"], ORG, bound))
    assert payload["graph_id"] == G_B["graph_id"]
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._graph_packs_read(G_SECRET["graph_id"], ORG, bound))
    assert excinfo.value.status_code == 403


def test_policy_scope_target_check_does_no_control_plane_io(monkeypatch):
    """The strict-policy target check uses the stamped default id only."""
    from tortoise import hosted_api as ha

    calls = []

    def _list(org_id):
        calls.append(org_id)
        return ROWS

    monkeypatch.setattr(ha, "_registry_graph_list", _list)
    # A registry-lane dict without the stamped default id: the check must fail
    # closed, never do a sync control-plane read on the event loop.
    unstamped = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": [],
    }
    assert ha._policy_data_target_id(unstamped) is None
    with pytest.raises(HTTPException):
        ha._require_scope(unstamped, "graphs:read", "points")
    assert calls == [], calls
    # With the resolver-stamped id, the granted default passes with no I/O.
    granted = dict(unstamped, default_graph_id="g_default",
                   read_graph_ids=["g_default"])
    ha._require_scope(granted, "graphs:read", "points")


def test_mcp_gate_refuses_malformed_unbound_write_with_asymmetric_read():
    from fastmcp.exceptions import AuthorizationError

    from tortoise import mcp_server

    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": ["g_a"],
    })
    with _policy_context(cred_policy=policy, effective_policy=policy,
                         graph_id=None, scopes=["graphs:read", "graphs:write"],
                         legacy_full=False, asymmetric=True), \
            pytest.raises(AuthorizationError):
        mcp_server._enforce_mcp_tool_scope("tortoise_ingest")


def test_plan_target_short_circuits_when_policy_grants_all(monkeypatch):
    """An unbound policy whose direction is 'all' needs no rows read."""
    calls = []

    def _rows(org_id):
        calls.append(org_id)
        return ROWS

    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", _rows)
    policy = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    with _policy_context(cred_policy=policy, effective_policy=policy,
                         graph_id=None):
        assert mcp_auth.plan_graph_target(None, writes=False) is None
        assert mcp_auth.plan_graph_target("default", writes=False) is None
    assert calls == [], calls


def test_graph_admin_write_all_allows_degraded_default_row(monkeypatch):
    """write_mode='all' never false-403s on a default row with no real id."""
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    async def _degraded(_org_id, _gid):
        return (f"org_{ORG}", None)

    monkeypatch.setattr(ha, "_resolve_graph_data_target", _degraded)
    org = {
        "org_id": ORG, "key_id": None, "session_user_id": "user-1",
        "legacy_full_access": True, "scopes": [], "graph_id": None,
    }
    org["_effective_policy"] = intersect_project_narrowing(
        ha._effective_policy_for_org(org),
        read_graphs=(G_A["graph_id"],), read_graphs_present=True)
    asyncio.run(ha._enforce_graph_admin_target_policy(org, ORG, "default"))


def test_registry_auth_stamps_default_graph_id_for_rest_policy(
        monkeypatch, tmp_path):
    """Registry-lane auth stamps default_graph_id so _require_scope stays I/O-free."""
    from unittest.mock import MagicMock

    from tortoise import hosted_api as ha
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "reg.db"))
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    sdk = TortoiseSDK(db_path=str(tmp_path / "reg.db"), namespace="registry")
    org = sdk._org_create("reg-default-team")
    default = next(r for r in sdk.list_memory_graphs(org["id"])
                   if (r.get("kind") or "") == "default")
    created = sdk._apikey_create(
        org["id"], "user-1", scopes=["graphs:read"], delegation_depth=None,
        read_scope_mode="selected", read_graph_ids=[default["graph_id"]],
    )
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: sdk)
    monkeypatch.setattr(ha, "last_used_due", lambda _kid: False)
    calls = []

    def _list(org_id):
        calls.append(org_id)
        return []

    monkeypatch.setattr(ha, "_registry_graph_list", _list)
    req = MagicMock()
    req.url.path = "/v1/team"
    req.headers = {"Authorization": f"Bearer {created['api_key']}"}
    req.state = MagicMock()
    resolved = asyncio.run(
        ha._get_current_org_registry(req, created["api_key"]))
    assert resolved["default_graph_id"] == default["graph_id"]
    ha._require_scope(resolved, "graphs:read", "points")
    assert calls == [], calls


def test_sense_making_visibility_switch_resolves_off_loop():
    import threading

    from tortoise import ep_visibility as epv
    from tortoise import sense_making_routes as smr

    prev = epv.get_ep_visibility_resolver()
    resolver_threads = []

    def _resolver(ctx):
        resolver_threads.append(threading.get_ident())
        return (frozenset({"a1"}) if ctx.get("graph_id") == G_A["graph_id"]
                else frozenset({"d1"}))

    epv.set_ep_visibility_resolver(_resolver)
    try:
        pre_ctx = {
            "surface": "http", "authenticated": True, "org_id": ORG,
            "graph_id": "g_default", "graph_namespace": f"org_{ORG}",
        }
        scoped = {"org_id": ORG, "graph_id": G_A["graph_id"],
                  "graph_namespace": G_A["namespace"]}

        async def _go():
            with epv._request_ep_visibility_frame(
                    pre_ctx, pre_resolved=frozenset({"d1"})):
                cm = await smr._visibility_scope_for_switch_async(scoped)
                with cm:
                    assert epv.current_ep_visibility_scope() == frozenset({"a1"})

        loop_thread = threading.get_ident()
        asyncio.run(_go())
        assert resolver_threads
        assert all(t != loop_thread for t in resolver_threads), resolver_threads
    finally:
        epv.set_ep_visibility_resolver(prev)


def test_mint_graph_validation_runs_off_loop(monkeypatch):
    """`_ensure_graph_exists` for mint targets must not run on the event loop."""
    from fastapi.testclient import TestClient

    from tortoise import hosted_api as ha

    seen = []

    def _ensure(org_id, gid):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append((gid, on_loop))

    monkeypatch.setattr(ha, "_ensure_graph_exists", _ensure)
    monkeypatch.setattr(ha, "_mint_key", lambda *a, **k: {
        "id": "kid", "key_plaintext": "tk_" + "a" * 32,
        "key_prefix": "tk_aaaaaaaa", "created_at": "2026-12-25T00:00:00Z",
        "expires_at": None, "graph_id": "g_primary",
        "scopes": ["graphs:read"], "delegation_depth": None,
        "read_scope_mode": "selected", "read_graph_ids": ["g_extra"],
    })
    for name in ("_key_created_analytics", "_abuse_evaluate_keys",
                 "_async_audit"):
        async def _noop(*a, **k):
            return None
        monkeypatch.setattr(ha, name, _noop)
    org = {"org_id": ORG, "key_id": None, "legacy_full_access": True,
           "scopes": [], "graph_id": None, "tier": "pro"}
    ha.app.dependency_overrides[ha.get_current_org_session] = lambda: org
    try:
        tc = TestClient(ha.app)
        r = tc.post("/v1/team/keys", json={
            "graph_id": "g_primary",
            "scopes": ["graphs:read"],
            "read_scope_mode": "selected", "read_graph_ids": ["g_extra"],
        })
        assert r.status_code == 200, r.text
        assert sorted(g for g, _ in seen) == ["g_extra", "g_primary"], seen
        assert not any(on_loop for _, on_loop in seen), seen
    finally:
        ha.app.dependency_overrides.pop(ha.get_current_org_session, None)


def test_project_narrowing_parse_error_fails_closed(monkeypatch):
    import tortoise.project_routing as pr
    from tortoise import hosted_api as ha

    def _boom(_headers):
        raise ValueError("bad header")

    monkeypatch.setattr(pr, "parse_project_narrowing_headers", _boom)
    org = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": True,
        "scopes": [], "graph_id": None,
    }
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._apply_project_narrowing_to_org(
            org, _FakeRequest({HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE})))
    assert excinfo.value.status_code == 400


def test_delete_lifecycle_key_allowed_on_own_bound_graph():
    from tortoise import hosted_api as ha

    ctx = {"org_id": ORG, "key_id": "k", "legacy_full_access": False,
           "scopes": ["graphs:delete"], "graph_id": G_A["graph_id"],
           "read_scope_mode": "legacy", "read_graph_ids": []}
    asyncio.run(ha._enforce_graph_admin_target_policy(
        ctx, ORG, G_A["graph_id"], required_scope="graphs:delete"))
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._enforce_graph_admin_target_policy(
            ctx, ORG, G_B["graph_id"], required_scope="graphs:delete"))
    assert excinfo.value.status_code == 403


def test_session_routes_refuse_project_narrowing_headers(monkeypatch):
    import tortoise.supabase_control as sc
    from tortoise import hosted_api as ha

    async def _mem(_user, _org):
        return {"role": "owner"}

    async def _org(_org_id):
        return {"id": ORG, "org_id": ORG, "name": "team"}

    monkeypatch.setattr(ha, "_membership_org", _mem)
    monkeypatch.setattr(ha, "_org_node", _org)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)

    # POST /v1/graphs — a narrowed session request may not create a graph.
    req = _FakeRequest({HEADER_WRITE_GRAPH: G_A["graph_id"]})
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.create_graph(
            {"org_id": ORG, "name": "new-graph"}, req, user={"user_id": "u"}))
    assert excinfo.value.status_code == 403

    # POST /v1/session/key — a narrowed session request may not mint a key.
    class _Reg:
        def __init__(self):
            self.calls = 0

        def query(self, _q, params=None):
            self.calls += 1
            rows = [("tid", "owner")] if self.calls == 1 else [("owner",)]
            result = type("R", (), {"result_set": rows})
            return result()

    class _Sdk:
        def _get_registry(self):
            return _Reg()

    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: _Sdk())
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha.session_key(
            {"purpose": "bootstrap"}, _FakeRequest({HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE}),
            user={"user_id": "u"}))
    assert excinfo2.value.status_code == 403


def test_list_graphs_filters_under_project_narrowing(monkeypatch):
    import tortoise.supabase_control as sc
    from tortoise import hosted_api as ha

    async def _mem(_user, _org):
        return {"role": "owner"}

    async def _org(_org_id):
        return {"id": ORG, "org_id": ORG, "name": "team"}

    class _Sdk:
        def list_memory_graphs(self, _org_id):
            return [dict(r) for r in ROWS]

        def _graph_active_key_count(self, _org_id, _real_id):
            return 0

    monkeypatch.setattr(ha, "_membership_org", _mem)
    monkeypatch.setattr(ha, "_org_node", _org)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: _Sdk())
    req = _FakeRequest({HEADER_READ_GRAPHS: G_A["graph_id"]})
    out = asyncio.run(ha.list_graphs(ORG, req, user={"user_id": "u"}))
    assert [g["graph_id"] for g in out] == [G_A["graph_id"]]


def test_key_driven_graph_provision_refuses_project_narrowing():
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    base = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:create"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    narrowed = intersect_project_narrowing(
        base, write_graph=None, write_graph_present=True)
    key_ctx = {"org_id": ORG, "key_id": "k", "legacy_full_access": False,
               "scopes": ["graphs:create"], "graph_id": None,
               "read_scope_mode": "legacy", "read_graph_ids": [],
               "_effective_policy": narrowed}
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.create_org_graph(ORG, {"name": "new-graph"}, key_ctx))
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error_code"] == "PROJECT_NARROWED_MINT_REFUSED"


def test_graph_packs_read_bound_key_drifted_namespace_still_refused(monkeypatch):
    from tortoise import hosted_api as ha

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    async def _drifted(_org_id, _gid):
        return ("org_drifted_ns", G_A["graph_id"])

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_resolve_graph_data_target", _drifted)
    monkeypatch.setattr(ha, "_graph_packs_view_for", lambda ns: (
        {"revision": 0, "configured": False, "namespaces": None}, []))
    bound = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": G_A["graph_id"],
        "graph_namespace": G_A["namespace"],
        "read_scope_mode": "selected", "read_graph_ids": [G_A["graph_id"]],
    }
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._graph_packs_read(G_A["graph_id"], ORG, bound))
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error_code"] == "GRAPH_SCOPED_KEY_CROSS_GRAPH"


def test_remaining_session_graph_routes_respect_project_narrowing(monkeypatch):
    import tortoise.supabase_control as sc
    from tortoise import hosted_api as ha

    async def _noop(*_a, **_k):
        return None

    async def _owner(*_a, **_k):
        return None

    async def _org(_org_id):
        return {"id": ORG, "org_id": ORG, "name": "team"}

    class _Sdk:
        def _trash_graphs(self, _org_id):
            return [{"graph_id": G_A["graph_id"], "name": "Alpha",
                     "deleted_at": "2026-01-01T00:00:00Z"},
                    {"graph_id": G_B["graph_id"], "name": "Beta",
                     "deleted_at": "2026-01-01T00:00:00Z"}]

    async def _row_probe(_org_id, gid):
        return {"graph_id": gid, "name": "Beta", "kind": "custom",
                "status": "deleted", "namespace": G_B["namespace"]}

    async def _ns(_org_id, _gid):
        return G_B["namespace"]

    async def _target(_org_id, _gid):
        return (G_B["namespace"], G_B["graph_id"])

    monkeypatch.setattr(ha, "_require_owner_admin_session", _owner)
    monkeypatch.setattr(ha, "_require_owner", _owner)
    monkeypatch.setattr(ha, "_org_node", _org)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_graph_row_probe", _row_probe)
    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _ns)
    monkeypatch.setattr(ha, "_resolve_graph_data_target", _target)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(ha, "_make_sdk", lambda namespace=None: _Sdk())
    req = _FakeRequest({HEADER_READ_GRAPHS: G_A["graph_id"]})

    # GET /v1/graphs/trash filters by the narrowed read grant.
    rows = asyncio.run(ha.list_trash(ORG, req, user={"user_id": "u"}))
    assert [r["graph_id"] for r in rows] == [G_A["graph_id"]]
    # GET /v1/graphs/trash/{id}/points refuses the unreadable graph.
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.trash_graph_points(
            G_B["graph_id"], ORG, req, user={"user_id": "u"}))
    assert excinfo.value.status_code == 403
    # POST /v1/graphs/trash/{id}/restore refuses under narrowing.
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha.restore_trash_graph(
            req, G_B["graph_id"], ORG, user={"user_id": "u"}))
    assert excinfo2.value.status_code == 403
    # GET /v1/graphs/{id}/export refuses the unreadable graph.
    with pytest.raises(HTTPException) as excinfo3:
        asyncio.run(ha.export_graph(
            G_B["graph_id"], req, ORG, user={"user_id": "u"}))
    assert excinfo3.value.status_code == 403
    # Org export/import refuse under narrowing headers too.
    with pytest.raises(HTTPException) as excinfo4:
        asyncio.run(ha.export_org(ORG, req, user={"user_id": "u"}))
    assert excinfo4.value.status_code == 403
    with pytest.raises(HTTPException) as excinfo5:
        asyncio.run(ha.import_org(ORG, req, user={"user_id": "u"}))
    assert excinfo5.value.status_code == 403


def test_project_narrowing_seam_tolerates_missing_request():
    from tortoise import hosted_api as ha

    org = {"org_id": ORG, "key_id": "k", "legacy_full_access": True,
           "scopes": [], "graph_id": None}
    assert asyncio.run(ha._apply_project_narrowing_to_org(org, None)) is org


def test_data_graph_name_ignores_falsy_graph_id_on_non_credential_dicts():
    from tortoise import hosted_api as ha

    name = ha._data_graph_name({"org_id": ORG, "graph_id": ""})
    assert name == ORG


def test_delete_lifecycle_key_asymmetric_and_narrowed_shapes():
    from tortoise import hosted_api as ha
    from tortoise.key_permissions import intersect_project_narrowing

    ctx = {"org_id": ORG, "key_id": "k", "legacy_full_access": False,
           "scopes": ["graphs:delete", "graphs:read"], "graph_id": None,
           "read_scope_mode": "selected", "read_graph_ids": ["g_a"]}
    # Unbound lifecycle key: org-wide grant (matches the route's auth gate).
    asyncio.run(ha._enforce_graph_admin_target_policy(
        ctx, ORG, G_A["graph_id"], required_scope="graphs:delete"))
    # Bound asymmetric lifecycle key: own graph allowed, sibling refused.
    bound = dict(ctx, graph_id=G_A["graph_id"])
    asyncio.run(ha._enforce_graph_admin_target_policy(
        bound, ORG, G_A["graph_id"], required_scope="graphs:delete"))
    with pytest.raises(HTTPException):
        asyncio.run(ha._enforce_graph_admin_target_policy(
            bound, ORG, G_B["graph_id"], required_scope="graphs:delete"))
    # Project write narrowing is honored: __none__ refuses; naming this
    # target allows; naming another graph refuses.
    from tortoise.project_routing import HEADER_WRITE_GRAPH
    none_narrowed = asyncio.run(ha._apply_project_narrowing_to_org(
        dict(bound), _FakeRequest({HEADER_WRITE_GRAPH: WRITE_GRAPH_NONE})))
    with pytest.raises(HTTPException):
        asyncio.run(ha._enforce_graph_admin_target_policy(
            none_narrowed, ORG, G_A["graph_id"],
            required_scope="graphs:delete"))
    ok_narrowed = asyncio.run(ha._apply_project_narrowing_to_org(
        dict(bound), _FakeRequest({HEADER_WRITE_GRAPH: G_A["graph_id"]})))
    asyncio.run(ha._enforce_graph_admin_target_policy(
        ok_narrowed, ORG, G_A["graph_id"], required_scope="graphs:delete"))
    other_narrowed = asyncio.run(ha._apply_project_narrowing_to_org(
        dict(ctx), _FakeRequest({HEADER_WRITE_GRAPH: G_A["graph_id"]})))
    with pytest.raises(HTTPException):
        asyncio.run(ha._enforce_graph_admin_target_policy(
            other_narrowed, ORG, G_B["graph_id"],
            required_scope="graphs:delete"))
    # intersect helper still imported/used by other tests
    _ = intersect_project_narrowing


def test_rotate_read_graph_filter_does_not_drop_on_outage(monkeypatch):
    from tortoise import hosted_api as ha

    def _missing(_org_id, _gid):
        raise HTTPException(status_code=404, detail="Unknown graph")

    monkeypatch.setattr(ha, "_ensure_graph_exists", _missing)
    assert ha._filter_active_graph_ids(ORG, ["g_a", "g_b"]) == []

    def _outage(_org_id, _gid):
        raise RuntimeError("control plane down")

    monkeypatch.setattr(ha, "_ensure_graph_exists", _outage)
    with pytest.raises(HTTPException) as excinfo:
        ha._filter_active_graph_ids(ORG, ["g_a"])
    assert excinfo.value.status_code == 503


def test_registry_mcp_apikey_verify_stamps_default_graph_id(
        monkeypatch, tmp_path):
    from tortoise.sdk import TortoiseSDK

    monkeypatch.delenv("TORTOISE_DB_URI", raising=False)
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "mcp-reg.db"))
    monkeypatch.setenv("TORTOISE_CONTROL_PLANE", "registry")
    sdk = TortoiseSDK(db_path=str(tmp_path / "mcp-reg.db"),
                      namespace="registry")
    org = sdk._org_create("mcp-reg-team")
    default = next(r for r in sdk.list_memory_graphs(org["id"])
                   if (r.get("kind") or "") == "default")
    created = sdk._apikey_create(org["id"], "user-1")
    resolved = sdk._apikey_verify(created["api_key"])
    assert resolved is not None
    assert resolved["default_graph_id"] == default["graph_id"]


def test_narrowed_key_mint_and_rotate_refused_and_discovery_union(monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise import mcp_server
    from tortoise.key_permissions import intersect_project_narrowing

    org = {"org_id": ORG, "key_id": None, "legacy_full_access": True,
           "scopes": [], "graph_id": None, "_project_narrowed": True,
           "session_user_id": "u"}
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha.create_api_key(None, None, org))
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error_code"] == "PROJECT_NARROWED_MINT_REFUSED"

    rot_org = {"org_id": ORG, "key_id": "caller", "legacy_full_access": False,
               "scopes": ["keys:manage"], "graph_id": None,
               "read_scope_mode": "legacy", "read_graph_ids": [],
               "delegation_depth": None, "_project_narrowed": True}
    with pytest.raises(HTTPException) as excinfo2:
        asyncio.run(ha.rotate_api_key("key-id", None, None, rot_org))
    assert excinfo2.value.status_code == 403
    assert excinfo2.value.detail["error_code"] == "PROJECT_NARROWED_MINT_REFUSED"

    # Discovery union: a single write target is discoverable with read grants.
    base = normalize_credential_policy({
        "key_id": "k", "legacy_full_access": True, "scopes": [],
        "graph_id": None, "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    policy = intersect_project_narrowing(
        base, write_graph=G_B["graph_id"], write_graph_present=True,
        read_graphs=(G_A["graph_id"],), read_graphs_present=True)

    class _Sdk:
        def _list_graphs(self):
            return [r["namespace"] for r in ROWS]

    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _Sdk())
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows",
                        lambda _org_id: ROWS)
    tok = mcp_auth._transport_mode.set("http")
    try:
        with _policy_context(cred_policy=policy, effective_policy=policy,
                             graph_id=None):
            out = mcp_server.tortoise_list_graphs()
    finally:
        mcp_auth._transport_mode.reset(tok)
    assert G_A["namespace"] in out and G_B["namespace"] in out
    assert G_SECRET["namespace"] not in out


def test_degraded_default_row_falls_back_to_stamped_default_id(monkeypatch):
    from tortoise import hosted_api as ha

    async def _org_node(_org_id):
        return {"org_id": ORG, "status": "active"}

    async def _degraded(_org_id, _gid):
        return (f"org_{ORG}", None)

    monkeypatch.setattr(ha, "_org_node", _org_node)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    monkeypatch.setattr(ha, "_resolve_graph_data_target", _degraded)
    monkeypatch.setattr(ha, "_graph_packs_view_for", lambda ns: (
        {"revision": 0, "configured": False, "namespaces": None}, []))
    bound_default = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": G_A["graph_id"],
        "graph_namespace": f"org_{ORG}",
        "read_scope_mode": "selected", "read_graph_ids": [G_A["graph_id"]],
        "default_graph_id": G_A["graph_id"],
    }
    payload = asyncio.run(
        ha._graph_packs_read("default", ORG, bound_default))
    assert payload["graph_id"] == "default"


def test_sense_making_degraded_default_switch_uses_stamped_default_id(
        monkeypatch):
    from tortoise import hosted_api as ha
    from tortoise import sense_making_routes as smr

    async def _degraded(_org_id, _gid):
        return ("org_default_ns", None)

    async def _ns(_org_id, _gid):
        return "org_default_ns"

    monkeypatch.setattr(ha, "_resolve_graph_data_target", _degraded)
    monkeypatch.setattr(ha, "_resolve_graph_data_namespace", _ns)
    monkeypatch.setattr(ha, "_ensure_not_suspended", lambda _o: None)
    org = {
        "org_id": ORG, "key_id": "k", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": G_A["graph_id"],
        "graph_namespace": G_A["namespace"],
        "read_scope_mode": "selected",
        "read_graph_ids": [G_A["graph_id"], G_B["graph_id"]],
        "default_graph_id": G_B["graph_id"],
    }
    scoped, _, _ = asyncio.run(smr._authorize_workspace_access(
        org, "read", "sense", graph_id="default"))
    assert scoped["graph_id"] == G_B["graph_id"]
