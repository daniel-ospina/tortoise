"""#17072 — decisions-list timeout attribution, disconnect cleanup, large fixture."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault("RATE_LIMIT_DISABLED", "1")

import pytest
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha
import tortoise.monitoring as monitoring
import tortoise.read_stages as read_stages
import tortoise.sense_making_routes as smr
from tortoise.hosted_api import TortoiseSDK, app, get_current_org_session_ungated
from tortoise.read_stages import (
    STAGE_RESPONSE,
    STAGE_SENSE_ACCESS,
    STAGE_SENSE_ENRICH,
    STAGE_SENSE_QUERY,
    STAGE_SENSE_SDK_ATTACH,
)

ORG_ID = "team-17072"


def _base_org() -> dict:
    return {
        "org_id": ORG_ID,
        "key_id": "test-17072-key",
        "tier": "pro",
        "graph_id": None,
        "graph_namespace": ORG_ID,
        "scopes": [],
        "legacy_full_access": True,
        "delegation_depth": None,
        "created_by_key_id": None,
        "actor_user_id": "9f2c1a40-0000-4a00-8000-000000000172",
        "membership_role": "owner",
        "max_users": 5,
        "max_graphs": 5,
        "max_points": 10000,
        "max_api_keys": 5,
        "max_sessions": None,
    }


@pytest.fixture
def sense_making_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "sm_17072.db")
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
    client = TestClient(app, raise_server_exceptions=False)

    def _seed_sdk(ns: str = ORG_ID) -> TortoiseSDK:
        return TortoiseSDK(db_path=db_file, namespace=ns)

    try:
        with client:
            yield client, org_state, _seed_sdk
    finally:
        app.dependency_overrides.pop(get_current_org_session_ungated, None)
        for ns in list(ha._FALLBACK_KEEPALIVE):
            anchor = ha._FALLBACK_KEEPALIVE.pop(ns, None)
            if anchor is not None:
                with contextlib.suppress(Exception):
                    anchor.close()


def _seed_large_decisions(sdk: TortoiseSDK) -> None:
    """~1,000 decision events: 100 optioned, 1 goal-linked, 15 filtered, 5 fake."""
    g = sdk._get_proj().g
    g.query(
        "UNWIND range(1, 1000) AS i "
        "CREATE (e:Event {id:'dec_'+toString(i), eventId:'dec_'+toString(i), "
        "name:'Decision '+toString(i), eventKind:'decision', status:'live', "
        "outdated:false, startedAt:toString(1000000 - i)})"
    )
    # Post-filter exclusions: retracted/outdated and a kind that only matches
    # the Cypher CONTAINS prefilter (`decision_note`), never the Python rule.
    g.query(
        "UNWIND range(991, 1000) AS i "
        "MATCH (e:Event {id:'dec_'+toString(i)}) SET e.outdated = true"
    )
    g.query(
        "UNWIND range(981, 985) AS i "
        "MATCH (e:Event {id:'dec_'+toString(i)}) SET e.status = 'retracted'"
    )
    g.query(
        "UNWIND range(1, 5) AS i "
        "CREATE (e:Event {id:'fake_'+toString(i), eventId:'fake_'+toString(i), "
        "name:'Not a decision '+toString(i), eventKind:'decision_note', "
        "status:'live', startedAt:toString(1000000 - i)})"
    )
    g.query(
        "UNWIND range(1, 100) AS i "
        "CREATE (o:Object {id:'opt_'+toString(i), name:'Option '+toString(i), "
        "objectKind:'core:Project', status:'live'}) "
        "WITH o, i MATCH (e:Event {id:'dec_'+toString(i)}) "
        "CREATE (o)-[:consideredIn]->(e)"
    )
    g.query(
        "CREATE (goal:Object {id:'goal_1', name:'Goal 1', "
        "objectKind:'core:goal', status:'live'})"
    )
    g.query(
        "MATCH (d:Event {id:'dec_500'}), (goal:Object {id:'goal_1'}) "
        "CREATE (d)-[:addresses]->(goal)"
    )


def _expected_visible_ids(*, deny: set[str] | None = None) -> tuple[list[str], int, int]:
    """Exact ordering/totals for the seeded fixture (limit=150, notes included)."""
    denied = deny or set()
    structured = [
        f"dec_{i}" for i in range(1, 101)
        if f"dec_{i}" not in denied
    ] + ["dec_500"]
    logged = [
        f"dec_{i}" for i in range(101, 1001)
        if i != 500
        and not (981 <= i <= 985 or 991 <= i <= 1000)
        and f"dec_{i}" not in denied
    ]
    combined = structured + logged
    return combined[:150], len(structured), len(logged)


class _DenySet:
    def __init__(self, denied: set[str]) -> None:
        self._denied = frozenset(denied)

    def allows_node(self, eid: str) -> bool:
        return eid not in self._denied


def _wait_for_rows(rows: list, predicate, timeout: float = 4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = [r for r in list(rows) if predicate(r)]
        if found:
            return found
        time.sleep(0.02)
    return []


@pytest.fixture
def analytics_rows(monkeypatch):
    rows: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org, ev, props: rows.append((org, ev, dict(props))))
    return rows


def test_slow_failing_decisions_read_reports_stage_and_exception_class(
        sense_making_client, monkeypatch, analytics_rows):
    client, _org_state, _seed = sense_making_client
    # Warm the SDK/projection attach so the slow function itself is the part
    # that reaches the bound, rather than a first-request cold open.
    warm = client.get("/v1/sense-making/decisions")
    assert warm.status_code == 200, warm.text
    monkeypatch.setattr(ha._mcp_auth, "_TRANSPORT_WAIT_BOUND_S", 0.25)

    def _slow_fail(*_args, **_kwargs):
        time.sleep(0.5)
        raise RuntimeError("simulated decisions read failure — tenant-secret")

    monkeypatch.setattr(smr, "list_sense_making_decisions", _slow_fail)

    resp = client.get("/v1/sense-making/decisions")
    assert resp.status_code == 504, resp.text
    assert "tenant-secret" not in resp.text

    breach = _wait_for_rows(
        analytics_rows, lambda r: r[1] == ha._TRANSPORT_WAIT_BOUND_EVENT)
    assert breach, analytics_rows
    breach_props = breach[0][2]
    assert breach_props["read_stage"] == STAGE_SENSE_QUERY, breach_props
    assert breach_props["error_class"] == "TimeoutError", breach_props
    assert set(breach_props) <= ha._ALLOWED_ANALYTICS_PROPS
    assert "tenant-secret" not in str(breach_props)

    outcome = _wait_for_rows(
        analytics_rows,
        lambda r: r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT)
    assert outcome, analytics_rows
    outcome_props = outcome[0][2]
    assert outcome_props["status"] == "failed", outcome_props
    assert outcome_props["error_class"] == "RuntimeError", outcome_props
    assert outcome_props["read_stage"] == STAGE_SENSE_QUERY, outcome_props
    assert set(outcome_props) <= ha._ALLOWED_ANALYTICS_PROPS
    assert "tenant-secret" not in str(outcome_props)
    assert not ha._pending_wait_bound_requests


@pytest.mark.asyncio
async def test_queued_read_cancellation_closes_sdk_once_and_never_runs_it(monkeypatch):
    timeline = read_stages.begin()

    class _Sdk:
        closed = 0

        def close(self):
            self.closed += 1

    sdk = _Sdk()

    async def _sdk_for(*_args, **_kwargs):
        return sdk

    monkeypatch.setattr(smr, "_data_sdk_for_route", _sdk_for)
    entered = asyncio.Event()
    submitted: dict = {}

    async def _never_claims(fn, *, op):
        submitted["fn"] = fn
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ha, "_read_offload", _never_claims)

    with read_stages.request_stages(timeline):
        task = asyncio.create_task(
            smr._run_read({}, lambda _sdk: {"ok": True}, op="sense_making.decisions"))
        await asyncio.wait_for(entered.wait(), 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert sdk.closed == 1
    snapshot = timeline.snapshot()
    assert snapshot["stage"] == STAGE_SENSE_QUERY
    assert snapshot["error_class"] == "CancelledError"
    # A raced worker cannot run against the already-closed handle.
    assert submitted["fn"]() is None
    assert sdk.closed == 1


@pytest.mark.asyncio
async def test_cancellation_during_cleanup_still_ends_cancelled(monkeypatch):
    close_started = threading.Event()
    release_close = threading.Event()

    class _Sdk:
        closed = 0

        def close(self):
            self.closed += 1
            close_started.set()
            release_close.wait(3.0)

    sdk = _Sdk()

    async def _sdk_for(*_args, **_kwargs):
        return sdk

    async def _fails_after_claim(fn, *, op):
        fn()
        raise ValueError("boom")

    def _boom(_sdk):
        raise ValueError("boom")

    monkeypatch.setattr(smr, "_data_sdk_for_route", _sdk_for)
    monkeypatch.setattr(ha, "_read_offload", _fails_after_claim)

    with read_stages.request_stages(read_stages.begin()):
        task = asyncio.create_task(smr._run_read({}, _boom, op="sense_making.decisions"))
        deadline = time.monotonic() + 3.0
        while not close_started.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert close_started.is_set(), "cleanup never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    release_close.set()
    assert sdk.closed == 1


@pytest.mark.asyncio
async def test_cancelled_running_read_retrieves_late_failure_class_only(
        monkeypatch, caplog):
    timeline = read_stages.begin()
    release = threading.Event()
    started = threading.Event()

    class _Sdk:
        closed = 0

        def close(self):
            self.closed += 1

    sdk = _Sdk()

    async def _sdk_for(*_args, **_kwargs):
        return sdk

    def _read(_sdk):
        started.set()
        release.wait(3.0)
        raise RuntimeError("post-disconnect secret-message")

    monkeypatch.setattr(smr, "_data_sdk_for_route", _sdk_for)

    with read_stages.request_stages(timeline):
        task = asyncio.create_task(
            smr._run_read({}, _read, op="sense_making.decisions"))
        deadline = time.monotonic() + 3.0
        while not started.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "read worker never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.ERROR, logger="tortoise.monitoring"):
        release.set()
        deadline = time.monotonic() + 3.0
        while sdk.closed == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    assert sdk.closed == 1
    assert timeline.snapshot()["error_class"] == "CancelledError"
    logs = [r.getMessage() for r in caplog.records]
    assert any("FAILED: RuntimeError" in line for line in logs), logs
    assert all("secret-message" not in line for line in logs), logs


def test_large_tenant_decisions_list_preserves_order_totals_without_per_decision_reads(
        sdk_factory, monkeypatch):
    sdk = sdk_factory()
    try:
        _seed_large_decisions(sdk)
        proj = sdk._get_proj()
        queries: list[str] = []

        class _RecordingGraph:
            def __init__(self, inner):
                self._inner = inner

            def ro_query(self, cypher, *args, **kwargs):
                queries.append(str(cypher))
                return self._inner.ro_query(cypher, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(proj, "g", _RecordingGraph(proj.g))
        denied = {"dec_50"}
        res = smr.list_sense_making_decisions(
            sdk, include_logged_notes=True, limit=150,
            visibility=_DenySet(denied))
        expected_ids, expected_structured, expected_logged = _expected_visible_ids(
            deny=denied)
        assert [d["decision_id"] for d in res["decisions"]] == expected_ids
        assert res["count"] == 150
        assert res["structured_count"] == expected_structured
        assert res["logged_notes_count"] == expected_logged
        assert "dec_50" not in [d["decision_id"] for d in res["decisions"]]
        by_id = {d["decision_id"]: d for d in res["decisions"]}
        assert by_id["dec_1"]["option_count"] == 1
        assert by_id["dec_1"]["structured"] is True
        assert by_id["dec_500"]["option_count"] == 0
        assert by_id["dec_500"]["linked_goal_count"] == 1
        assert by_id["dec_500"]["structured"] is True
        # Batch reads only: no per-decision fetch over the ~1,000-event fixture.
        assert len(queries) <= 6, queries
        assert all("properties(" not in q for q in queries), queries
    finally:
        sdk.close()


def test_hosted_decisions_route_marks_every_stage_under_constrained_executor(
        sense_making_client, monkeypatch):
    client, _org_state, seed_sdk = sense_making_client
    sdk = seed_sdk()
    try:
        _seed_large_decisions(sdk)
    finally:
        sdk.close()

    timelines: list = []
    real_begin = read_stages.begin

    def _capture_begin(started_at=None):
        timeline = real_begin(started_at)
        timelines.append(timeline)
        return timeline

    monkeypatch.setattr(read_stages, "begin", _capture_begin)
    orig_workers = monitoring.CONTROL_PLANE_READ_WORKERS
    worker_name = monitoring.CONTROL_PLANE_READ_WORKER_NAME
    monitoring.CONTROL_PLANE_READ_WORKERS = 1
    monitoring.reset_daemon_worker(worker_name)
    try:
        started = time.monotonic()
        resp = client.get(
            "/v1/sense-making/decisions",
            params={"include_logged_notes": "true", "limit": 150},
        )
        elapsed = time.monotonic() - started
    finally:
        monitoring.CONTROL_PLANE_READ_WORKERS = orig_workers
        monitoring.reset_daemon_worker(worker_name)

    assert resp.status_code == 200, resp.text
    assert elapsed < ha._mcp_auth._TRANSPORT_WAIT_BOUND_S
    body = resp.json()
    expected_ids, expected_structured, expected_logged = _expected_visible_ids()
    assert [d["decision_id"] for d in body["decisions"]] == expected_ids
    assert body["structured_count"] == expected_structured
    assert body["logged_notes_count"] == expected_logged

    assert timelines, "the wait-bound middleware created no read timeline"
    timeline = timelines[-1]
    spent = timeline.spent_ms()
    assert {STAGE_SENSE_ACCESS, STAGE_SENSE_SDK_ATTACH,
            STAGE_SENSE_QUERY, STAGE_SENSE_ENRICH} <= set(spent), spent
    assert timeline.current() == STAGE_RESPONSE
