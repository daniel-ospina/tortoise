"""#16988 — honest degraded/stale-cache projection status on /v1/sense-making/*."""
from __future__ import annotations

import ast
import contextlib
import os
import time
from datetime import UTC, datetime
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.sense_making_routes as smr
from tortoise import graph_storage as gs
from tortoise import monitoring
from tortoise.graph_storage import GraphStorageReading
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated

ORG_ID = "team-16988"
HEALTHY = {
    "healthy": True,
    "cache_degraded": False,
    "partial_cache": False,
    "reason": None,
}


def _base_org() -> dict:
    return {
        "org_id": ORG_ID,
        "key_id": "test-16988-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": ORG_ID,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000169",
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }


@pytest.fixture(autouse=True)
def _clean_projection_status_sources():
    monitoring._WRITE_STAGES.clear()
    with gs._live_cache_lock:
        gs._live_cache.clear()
        gs._live_names_cache.clear()
    yield
    monitoring._WRITE_STAGES.clear()
    with gs._live_cache_lock:
        gs._live_cache.clear()
        gs._live_names_cache.clear()


@pytest.fixture
def sense_making_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sm_16988.db")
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

    async def _noop_limit(*_a, **_kw):
        return {"allowed": True}

    monkeypatch.setattr(ha, "_check_org_limit_off_loop", _noop_limit)
    monkeypatch.setattr(ha, "_record_write_op", lambda *a, **kw: None)
    monkeypatch.setattr(ha, "_enqueue_dream", lambda *a, **kw: None)

    app.dependency_overrides[get_current_org_session_ungated] = _override_org
    client = TestClient(app)

    def _seed_sdk(ns: str = ORG_ID) -> TortoiseSDK:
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


def _seed_graph(seed_sdk) -> dict[str, str]:
    sdk = seed_sdk()
    try:
        goal = sdk.create_entity("object", "Cut p99 latency", objectKind="core:goal")["node"]["id"]
        decision = sdk.create_entity("event", "Pick cache strategy", eventKind="decision")["node"]["id"]
        option = sdk.create_entity("object", "Partial hot cache", objectKind="core:Project")["node"]["id"]
        sdk.link_entities("consideredIn", option, decision)
        service = sdk.create_entity("object", "Billing Service", objectKind="dev:service")["node"]["id"]
        point = sdk.create_entity("point", "Cache reads stay available", status="live")["node"]["id"]
        return {
            "goal": goal,
            "decision": decision,
            "service": service,
            "point": point,
        }
    finally:
        sdk.close()


def test_every_sense_making_response_carries_healthy_projection_status(sense_making_client):
    client, _org_state, seed_sdk = sense_making_client
    ids = _seed_graph(seed_sdk)

    get_paths = [
        "/v1/sense-making/search?q=Cache",
        "/v1/sense-making/goals",
        f"/v1/sense-making/goals/{ids['goal']}",
        "/v1/sense-making/work",
        "/v1/sense-making/spine",
        "/v1/sense-making/focus-options",
        "/v1/sense-making/decisions",
        f"/v1/sense-making/decisions/{ids['decision']}",
        f"/v1/sense-making/entities/{ids['point']}/history",
        "/v1/sense-making/model/blueprint",
        "/v1/sense-making/model/kinds/dev%3Aservice",
        f"/v1/sense-making/entities/{ids['service']}/neighborhood",
        "/v1/sense-making/indicators/feeds",
        "/v1/sense-making/clarify",
        "/v1/sense-making/drift",
    ]
    for path in get_paths:
        resp = client.get(path)
        assert resp.status_code == 200, (path, resp.text)
        assert resp.json()["projection_status"] == HEALTHY, path

    cands = client.post(
        "/v1/relations/candidates",
        json={"from_id": ids["goal"], "to_id": ids["service"]},
    )
    assert cands.status_code == 200, cands.text
    assert cands.json()["projection_status"] == HEALTHY

    created = client.post("/v1/sense-making/goals", json={"title": "Status-carrying write"})
    assert created.status_code == 200, created.text
    assert created.json()["projection_status"] == HEALTHY

    routed_names = {
        node.name
        for node in ast.parse(Path(smr.__file__).read_text()).body
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and any("router." in ast.unparse(d) for d in node.decorator_list)
    }
    assert routed_names, "the route inventory must not be empty"
    tree = ast.parse(Path(smr.__file__).read_text())
    missing = []
    for node in tree.body:
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if not any("router." in ast.unparse(d) for d in node.decorator_list):
            continue
        source = ast.get_source_segment(Path(smr.__file__).read_text(), node) or ""
        if "_run_read(" not in source and "_run_write(" not in source and "projection_status" not in source:
            missing.append(node.name)
    assert missing == [], f"routes without the shared projection_status seam: {missing}"


def test_real_eviction_partial_residency_flips_partial_cache(sense_making_client):
    client, _org_state, seed_sdk = sense_making_client
    _seed_graph(seed_sdk)

    from tortoise.projection_eviction import _declare_partial_residency

    sdk = seed_sdk()
    try:
        _declare_partial_residency(sdk._get_proj().g)
    finally:
        sdk.close()

    resp = client.get("/v1/sense-making/goals")
    assert resp.status_code == 200, resp.text
    assert resp.json()["projection_status"] == {
        "healthy": False,
        "cache_degraded": False,
        "partial_cache": True,
        "reason": "eviction_partial_cache",
    }


def test_cache_fold_failure_flips_cache_degraded(sense_making_client):
    client, _org_state, seed_sdk = sense_making_client
    _seed_graph(seed_sdk)

    monitoring.record_write_stage(
        "cache_fold", 0.01, op="test", outcome="error"
    )

    resp = client.get("/v1/sense-making/goals")
    assert resp.status_code == 200, resp.text
    assert resp.json()["projection_status"] == {
        "healthy": False,
        "cache_degraded": True,
        "partial_cache": False,
        "reason": "cache_fold_lag",
    }


def test_storage_pressure_flips_cache_degraded_only_at_the_hard_stop(sense_making_client):
    client, _org_state, seed_sdk = sense_making_client
    _seed_graph(seed_sdk)

    reading = GraphStorageReading(
        graph_name="org_16988",
        total_mb=200.0,
        indices_mb=0.0,
        samples=1,
        repeats=1,
        readings_mb=(200.0,),
        min_mb=200.0,
        max_mb=200.0,
        spread_mb=0.0,
        measured_at=datetime.now(UTC).isoformat(),
        ok=True,
        error=None,
    )
    with gs._live_cache_lock:
        gs._live_cache[(ORG_ID, reading.graph_name)] = (time.monotonic(), reading)
        gs._live_names_cache[ORG_ID] = (time.monotonic(), (reading.graph_name,))

    resp = client.get("/v1/sense-making/goals")
    assert resp.status_code == 200, resp.text
    assert resp.json()["projection_status"] == {
        "healthy": False,
        "cache_degraded": True,
        "partial_cache": False,
        "reason": "projection_storage_pressure",
    }

    below_stop = GraphStorageReading(
        graph_name="org_16988",
        total_mb=80.0,
        indices_mb=0.0,
        samples=1,
        repeats=1,
        readings_mb=(80.0,),
        min_mb=80.0,
        max_mb=80.0,
        spread_mb=0.0,
        measured_at=datetime.now(UTC).isoformat(),
        ok=True,
        error=None,
    )
    with gs._live_cache_lock:
        gs._live_cache[(ORG_ID, below_stop.graph_name)] = (time.monotonic(), below_stop)
        gs._live_names_cache[ORG_ID] = (time.monotonic(), (below_stop.graph_name,))

    healthy_resp = client.get("/v1/sense-making/goals")
    assert healthy_resp.status_code == 200, healthy_resp.text
    assert healthy_resp.json()["projection_status"] == HEALTHY


def test_projection_error_or_missing_handle_reports_projection_unavailable():
    from tortoise.sense_making_health import projection_status

    class _RaisingGraph:
        def query(self, *_args, **_kwargs):
            raise RuntimeError("graph read failed")

    class _Proj:
        g = _RaisingGraph()

    class _Sdk:
        _proj = _Proj()

    status = projection_status(sdk=_Sdk(), org={"org_id": ORG_ID, "tier": "pro"})
    assert status == {
        "healthy": False,
        "cache_degraded": True,
        "partial_cache": False,
        "reason": "projection_unavailable",
    }

    class _NoProjectionSdk:
        _proj = None

    missing = projection_status(sdk=_NoProjectionSdk(), org={"org_id": ORG_ID, "tier": "pro"})
    assert missing == {
        "healthy": False,
        "cache_degraded": True,
        "partial_cache": False,
        "reason": "projection_unavailable",
    }
