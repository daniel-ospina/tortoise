"""#13173 step 1 — record what happened to an ABANDONED wait-bound dispatch.

A refusal at the transport wait bound leaves the dispatch running. Before this
change both abandonment callbacks (``mcp_server._hold_mcp_dispatch_after_request``
and ``hosted_api._track_wait_bound_request``) retrieved the late exception and
discarded the outcome, so "how often does a refused write land?" was
unmeasurable from the product's own data.

This file pins the observability-only step:

* landed vs failed vs cancelled outcomes are recorded on BOTH the MCP and REST
  wait-bound paths;
* the outcome is in the in-process health counter (by surface/outcome/tool),
  in a structured log line, and in an analytics row joinable to the breach row;
* the already-allowlisted ``idempotency_fingerprint`` is present on both rows
  (``""`` when unkeyed; a server-computed hash when keyed — never the raw
  client header or args);
* no wire schema / allowlist change was introduced.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

import pytest

from tortoise import hosted_api as ha
from tortoise import mcp_auth as ma
from tortoise import mcp_server as ms
from tortoise import monitoring


class _Done:
    """Minimal future stand-in for the telemetry pool's bounded submit().

    A completed Future runs a registered callback immediately; a no-op here left
    the entry in the process-global `mcp_server._pending_telemetry` after the
    test, reddening any later telemetry test sharing the worker.
    """

    def add_done_callback(self, cb):
        cb(self)

    def cancelled(self):
        return False

    def exception(self):
        return None


class _InlineWorker:
    def submit(self, fn):
        fn()
        return _Done()


@pytest.fixture
def inline_telemetry(monkeypatch):
    """Run telemetry closures inline so analytics rows are deterministic."""
    monkeypatch.setattr(
        monitoring, "control_plane_worker",
        lambda _name: _InlineWorker())


@pytest.fixture
def analytics_rows(monkeypatch):
    rows: list = []
    monkeypatch.setattr(
        ha, "_track_analytics_event",
        lambda org, ev, props: rows.append((org, ev, dict(props))))
    return rows


async def _wait_new_task(pending: set, before: set, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        new = [t for t in pending if t not in before]
        if new:
            return new[0]
        await asyncio.sleep(0.005)
    raise AssertionError("no new abandoned task was registered")


async def _wait_settled(pending: set, task, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task not in pending:
            return
        await asyncio.sleep(0.005)
    raise AssertionError("abandoned task callback never ran")


def _outcomes() -> dict:
    return monitoring.wait_bound_outcome_counts()


def test_the_health_surface_carries_the_outcome_channel_at_zero():
    channel = monitoring.metrics()["wait_bound_outcomes"]
    assert set(channel) == {
        "total", "by_surface", "by_outcome", "by_surface_outcome", "by_tool",
        "error"}
    assert set(channel["by_surface"]) == {"mcp", "rest"}
    assert set(channel["by_outcome"]) == {"landed", "failed", "cancelled"}
    assert channel["error"] is None


def test_the_outcome_lexicon_is_the_closed_landed_failed_cancelled_set():
    # The `"idempotency_fingerprint" in ha._ALLOWED_ANALYTICS_PROPS` assertion was
    # dropped here (#13173 review P3): that prop is pre-existing and untouched
    # by this diff, so no mutation of the change could redden it (#3442 rule 3).
    # The prop IS still guarded where this diff touches it: the behavioural
    # tests below assert `set(props) <= ha._ALLOWED_ANALYTICS_PROPS` on the rows
    # that now carry `idempotency_fingerprint`.
    assert {"landed", "failed", "cancelled"} == set(
        monitoring.WAIT_BOUND_OUTCOMES)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["landed", "failed", "cancelled"])
async def test_rest_abandoned_dispatch_outcome_is_recorded(
        outcome, monkeypatch, inline_telemetry, analytics_rows, caplog):
    from test_transport_wait_bound import _drive, _scope

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    key = f"idem-13173-rest-{outcome}"
    org = f"org-13173-rest-{outcome}"
    raw_route = "/v1/points/123456789"
    route = "/v1/points"  # bounded route class, never the raw id path
    started = asyncio.Event()

    async def app(scope, receive, send):
        started.set()
        if outcome == "cancelled":
            await asyncio.Event().wait()
        await asyncio.sleep(0.25)
        if outcome == "failed":
            raise RuntimeError("abandoned rest dispatch failed")
        await send({"type": "http.response.start", "status": 200,
                    "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    scope = _scope(raw_route, method="POST",
                   headers=[("X-Idempotency-Key", key),
                            ("X-Identity-Sentinel", "no-raw-pii")])
    scope["state"] = {"org_id": org}
    before_tasks = set(ha._pending_wait_bound_requests)
    before_counts = _outcomes()
    caplog.clear()
    with caplog.at_level(logging.INFO):
        rec = await _drive(ha.WaitBoundMiddleware(app), scope)
        assert rec.status == 504
        task = await _wait_new_task(ha._pending_wait_bound_requests,
                                    before_tasks)
        await started.wait()
        if outcome == "cancelled":
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        else:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), 2.0)
        await _wait_settled(ha._pending_wait_bound_requests, task)

    expected_fp = ma.wait_bound_idempotency_fingerprint(org, route, key)
    assert expected_fp and expected_fp != key

    after_counts = _outcomes()
    assert after_counts["by_surface_outcome"]["rest"][outcome] - \
        before_counts["by_surface_outcome"]["rest"][outcome] == 1
    assert after_counts["by_outcome"][outcome] - \
        before_counts["by_outcome"][outcome] == 1
    assert after_counts["by_tool"][route][outcome] - \
        before_counts["by_tool"].get(route, {}).get(outcome, 0) == 1

    breach = [r for r in analytics_rows
              if r[1] == ha._TRANSPORT_WAIT_BOUND_EVENT]
    assert len(breach) == 1, analytics_rows
    assert breach[0][0] == org
    assert breach[0][2]["path"] == route
    assert breach[0][2]["idempotency_fingerprint"] == expected_fp
    assert set(breach[0][2]) <= ha._ALLOWED_ANALYTICS_PROPS
    assert key not in json.dumps(breach[0][2])
    assert "no-raw-pii" not in json.dumps(breach[0][2])

    done_rows = [r for r in analytics_rows
                 if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT]
    assert len(done_rows) == 1, analytics_rows
    assert done_rows[0][0] == org
    props = done_rows[0][2]
    assert props["status"] == outcome
    assert props["path"] == route
    assert props["method"] == "POST"
    assert props["idempotency_fingerprint"] == expected_fp
    assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS
    assert key not in json.dumps(props)
    assert "no-raw-pii" not in json.dumps(props)

    logs = [r.getMessage() for r in caplog.records
            if "wait-bound abandoned dispatch outcome" in r.getMessage()]
    assert len(logs) == 1, logs
    line = logs[0]
    assert f"outcome={outcome}" in line
    assert f"route={route} " in line
    assert raw_route not in line
    assert f"org_id={org}" in line
    assert f"idempotency_fingerprint={expected_fp}" in line
    assert key not in line
    breach_logs = [r.getMessage() for r in caplog.records
                   if "transport wait bound" in r.getMessage()]
    assert any(f"idempotency_fingerprint={expected_fp}" in m
               for m in breach_logs), breach_logs


@pytest.mark.asyncio
async def test_rest_handled_error_status_is_recorded_as_failed(
        monkeypatch, inline_telemetry, analytics_rows):
    from test_transport_wait_bound import _drive, _scope, _slow_app

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    scope = _scope("/v1/points/123456789", method="POST")
    scope["state"] = {"org_id": "org-13173-rest-429"}
    before_tasks = set(ha._pending_wait_bound_requests)
    before = _outcomes()["by_surface_outcome"]["rest"]
    rec = await _drive(ha.WaitBoundMiddleware(
        _slow_app(0.25, status=429)), scope)
    assert rec.status == 504
    task = await _wait_new_task(ha._pending_wait_bound_requests, before_tasks)
    await asyncio.wait_for(task, 2.0)
    await _wait_settled(ha._pending_wait_bound_requests, task)

    after = _outcomes()["by_surface_outcome"]["rest"]
    assert after["failed"] - before["failed"] == 1
    assert after["landed"] - before["landed"] == 0
    done_rows = [r for r in analytics_rows
                 if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT]
    assert len(done_rows) == 1 and done_rows[0][2]["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["landed", "failed", "cancelled"])
async def test_mcp_abandoned_dispatch_outcome_is_recorded(
        outcome, monkeypatch, inline_telemetry, analytics_rows, caplog):
    from fastmcp.tools import FunctionTool

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    key = f"idem-13173-mcp-{outcome}"
    org = f"org-13173-mcp-{outcome}"
    tool_name = f"_bound_13173_{outcome}"
    monkeypatch.setattr(ms, "_wait_bound_idempotency_key",
                        lambda arguments=None: key)

    async def _tool():
        if outcome == "cancelled":
            await asyncio.Event().wait()
        await asyncio.sleep(0.25)
        if outcome == "failed":
            raise RuntimeError("abandoned mcp dispatch failed")
        return {"ok": True}

    ms.mcp.add_tool(FunctionTool.from_function(
        _tool, name=tool_name, description="wait-bound outcome test"))
    org_token = ma._current_org_id.set(org)
    before_tasks = set(ms._pending_mcp_wait_bound)
    before_counts = _outcomes()
    caplog.clear()
    try:
        with caplog.at_level(logging.INFO):
            result = await ms.mcp.call_tool(tool_name)
            assert getattr(result, "is_error", False) is True
            assert result.meta == {ms._WAIT_BOUND_META_KEY: True}
            task = await _wait_new_task(ms._pending_mcp_wait_bound,
                                        before_tasks)
            if outcome == "cancelled":
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            else:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(task), 2.0)
            await _wait_settled(ms._pending_mcp_wait_bound, task)
    finally:
        ma._current_org_id.reset(org_token)
        with contextlib.suppress(Exception):
            ms.mcp.local_provider.remove_tool(tool_name)
        ms._pending_mcp_wait_bound_telemetry.clear()
        ha._pending_wait_bound_telemetry.clear()

    expected_fp = ma.wait_bound_idempotency_fingerprint(org, "/mcp", key)
    assert expected_fp and expected_fp != key

    after_counts = _outcomes()
    assert after_counts["by_surface_outcome"]["mcp"][outcome] - \
        before_counts["by_surface_outcome"]["mcp"][outcome] == 1
    assert after_counts["by_outcome"][outcome] - \
        before_counts["by_outcome"][outcome] == 1
    assert after_counts["by_tool"][tool_name][outcome] - \
        before_counts["by_tool"].get(tool_name, {}).get(outcome, 0) == 1

    breach = [r for r in analytics_rows
              if r[1] == ha._TRANSPORT_WAIT_BOUND_EVENT
              and r[2].get("tool_name") == tool_name]
    assert len(breach) == 1, analytics_rows
    assert breach[0][0] == org
    assert breach[0][2]["idempotency_fingerprint"] == expected_fp
    assert set(breach[0][2]) <= ha._ALLOWED_ANALYTICS_PROPS
    assert key not in json.dumps(breach[0][2])

    done_rows = [r for r in analytics_rows
                 if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT
                 and r[2].get("tool_name") == tool_name]
    assert len(done_rows) == 1, analytics_rows
    assert done_rows[0][0] == org
    props = done_rows[0][2]
    assert props["status"] == outcome
    assert props["path"] == "/mcp"
    assert props["method"] == "POST"
    assert props["idempotency_fingerprint"] == expected_fp
    assert set(props) <= ha._ALLOWED_ANALYTICS_PROPS
    assert key not in json.dumps(props)

    logs = [r.getMessage() for r in caplog.records
            if "wait-bound abandoned dispatch outcome" in r.getMessage()
            and f"tool={tool_name}" in r.getMessage()]
    assert len(logs) == 1, logs
    line = logs[0]
    assert f"outcome={outcome}" in line
    assert "route=/mcp" in line
    assert f"org_id={org}" in line
    assert f"idempotency_fingerprint={expected_fp}" in line
    assert key not in line
    breach_logs = [r.getMessage() for r in caplog.records
                   if "transport wait bound" in r.getMessage()]
    assert any(f"idempotency_fingerprint={expected_fp}" in m
               for m in breach_logs), breach_logs


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["safe_error", "is_error_result"])
async def test_mcp_handled_failure_result_is_recorded_as_failed(
        mode, monkeypatch, inline_telemetry, analytics_rows):
    from fastmcp.tools import FunctionTool

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    tool_name = f"_bound_13173_handled_{mode}"

    async def _tool():
        await asyncio.sleep(0.25)
        if mode == "safe_error":
            return ms._SafeError({"error": "quota exceeded",
                                  "code": "ERR_QUOTA"})
        return ms.ToolResult(content="tool failed", is_error=True)

    ms.mcp.add_tool(FunctionTool.from_function(
        _tool, name=tool_name, description="wait-bound handled failure test"))
    before_tasks = set(ms._pending_mcp_wait_bound)
    before = _outcomes()["by_surface_outcome"]["mcp"]
    try:
        result = await ms.mcp.call_tool(tool_name)
        assert getattr(result, "is_error", False) is True
        task = await _wait_new_task(ms._pending_mcp_wait_bound, before_tasks)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), 2.0)
        await _wait_settled(ms._pending_mcp_wait_bound, task)
    finally:
        with contextlib.suppress(Exception):
            ms.mcp.local_provider.remove_tool(tool_name)
        ms._pending_mcp_wait_bound_telemetry.clear()
        ha._pending_wait_bound_telemetry.clear()

    after = _outcomes()["by_surface_outcome"]["mcp"]
    assert after["failed"] - before["failed"] == 1
    assert after["landed"] - before["landed"] == 0
    done_rows = [r for r in analytics_rows
                 if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT
                 and r[2].get("tool_name") == tool_name]
    assert len(done_rows) == 1 and done_rows[0][2]["status"] == "failed"


@pytest.mark.asyncio
async def test_middleware_adopts_seam_identity_for_reverse_order_join(
        monkeypatch, inline_telemetry, analytics_rows):
    """In the reverse-order/json_response race a middleware refusal must emit
    a breach row carrying the SAME org/tool/fingerprint the seam's outcome row
    will carry — otherwise the two cannot be joined."""
    from test_transport_wait_bound import _drive, _scope, _slow_app

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    key = "idem-13173-join"
    org = "org-13173-join"
    fp = ma.wait_bound_idempotency_fingerprint(org, "/mcp", key)
    state = {
        "org_id": "",
        ma.WAIT_BOUND_IDENTITY_STATE_KEY: {
            "org_id": org,
            "tool_name": "tortoise_create_point",
            "idempotency_fingerprint": fp,
        },
    }
    scope = _scope("/mcp/", method="POST",
                   headers=[("X-Idempotency-Key", key)])
    scope["state"] = state
    before_tasks = set(ha._pending_wait_bound_requests)
    rec = await _drive(ha.WaitBoundMiddleware(_slow_app(0.25)), scope)
    assert rec.status == 504
    task = await _wait_new_task(ha._pending_wait_bound_requests, before_tasks)
    await asyncio.wait_for(task, 2.0)
    await _wait_settled(ha._pending_wait_bound_requests, task)

    breach = [r for r in analytics_rows
              if r[1] == ha._TRANSPORT_WAIT_BOUND_EVENT]
    assert len(breach) == 1
    assert breach[0][0] == org
    assert breach[0][2]["path"] == "/mcp"
    assert breach[0][2]["tool_name"] == "tortoise_create_point"
    assert breach[0][2]["idempotency_fingerprint"] == fp
    assert not [r for r in analytics_rows
                if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT]


@pytest.mark.asyncio
async def test_mcp_seam_publishes_identity_on_shared_scope_state(monkeypatch):
    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    started_at = time.monotonic() - 0.05
    shared = {"_wait_bound_t0": started_at}
    monkeypatch.setattr(ms, "_wait_bound_state", lambda: shared)
    monkeypatch.setattr(ms, "_wait_bound_arrival", lambda: started_at)
    monkeypatch.setattr(ms, "_wait_bound_idempotency_key",
                        lambda arguments=None: "idem-13173-seam")

    async def _dispatch(name, arguments, *, version=None, run_middleware=True):
        await asyncio.sleep(0.25)
        return {"ok": True}

    monkeypatch.setattr(ms, "_original_call_tool", _dispatch)
    org = "org-13173-seam"
    org_token = ma._current_org_id.set(org)
    before_tasks = set(ms._pending_mcp_wait_bound)
    try:
        result = await ms._await_under_mcp_wait_bound(
            "tortoise_create_point", {}, version=None)
        assert getattr(result, "is_error", False) is True
        identity = shared.get(ma.WAIT_BOUND_IDENTITY_STATE_KEY)
        assert identity == {
            "org_id": org,
            "tool_name": "tortoise_create_point",
            "idempotency_fingerprint": ma.wait_bound_idempotency_fingerprint(
                org, "/mcp", "idem-13173-seam"),
        }
        task = await _wait_new_task(ms._pending_mcp_wait_bound, before_tasks)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), 2.0)
        await _wait_settled(ms._pending_mcp_wait_bound, task)
    finally:
        ma._current_org_id.reset(org_token)
        ms._pending_mcp_wait_bound_telemetry.clear()
        ha._pending_wait_bound_telemetry.clear()


def _wait_for_row(rows, predicate, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = [r for r in list(rows) if predicate(r)]
        if found:
            return found
        time.sleep(0.02)
    return []


@pytest.mark.asyncio
async def test_mcp_surface_middleware_refusal_does_not_record_false_landed(
        monkeypatch, inline_telemetry, analytics_rows):
    """The middleware's tracked `/mcp` task is the outer ASGI request, not the
    tool dispatch. A pre-SSE refusal must NOT record `landed` for an abandoned
    dispatch (none may have run); the MCP seam owns that surface's outcomes."""
    from test_transport_wait_bound import _drive, _scope, _slow_app

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    key = "idem-13173-presse"
    scope = _scope("/mcp/", method="POST",
                   headers=[("X-Idempotency-Key", key)])
    scope["state"] = {"org_id": "org-13173-presse"}
    before_mcp = dict(_outcomes()["by_surface_outcome"]["mcp"])
    before_tasks = set(ha._pending_wait_bound_requests)
    rec = await _drive(ha.WaitBoundMiddleware(_slow_app(0.25)), scope)
    assert rec.status == 504
    task = await _wait_new_task(ha._pending_wait_bound_requests, before_tasks)
    await asyncio.wait_for(task, 2.0)
    await _wait_settled(ha._pending_wait_bound_requests, task)

    assert _outcomes()["by_surface_outcome"]["mcp"] == before_mcp
    assert not [r for r in analytics_rows
                if r[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT]
    # /mcp/ normalises to the same fingerprint target the seam uses (/mcp),
    # so a reverse-order breach row and the seam outcome row can join.
    breach = [r for r in analytics_rows
              if r[1] == ha._TRANSPORT_WAIT_BOUND_EVENT]
    assert len(breach) == 1
    assert breach[0][2]["path"] == "/mcp"
    assert breach[0][2]["idempotency_fingerprint"] == (
        ma.wait_bound_idempotency_fingerprint("org-13173-presse", "/mcp", key))


@pytest.mark.parametrize("keyed", [True, False])
def test_mcp_http_request_fingerprint_reaches_breach_and_outcome(
        keyed, monkeypatch, analytics_rows):
    """Exercises the REAL FastMCP HTTP request context for the MCP header
    extraction (no monkeypatching of `_wait_bound_idempotency_key`)."""
    from contextlib import asynccontextmanager

    from fastmcp.tools import FunctionTool
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.testclient import TestClient
    from test_transport_wait_bound import _MCP_HEADERS, _parse_sse

    monkeypatch.setattr(ma, "_TRANSPORT_WAIT_BOUND_S", 0.05)
    tool_name = f"_bound_13173_http_{'keyed' if keyed else 'unkeyed'}"
    key = f"idem-13173-http-{keyed}"

    async def _tool():
        await asyncio.sleep(0.25)
        return {"ok": True}

    ms.mcp.add_tool(FunctionTool.from_function(
        _tool, name=tool_name, description="wait-bound http outcome test"))
    try:
        app = ms.create_http_app(auth_mode="none")

        @asynccontextmanager
        async def _lifespan(parent_app):
            async with app.lifespan(app):
                yield

        parent = Starlette(lifespan=_lifespan,
                           routes=[Mount("/mcp", app=app)])
        headers = dict(_MCP_HEADERS)
        if keyed:
            headers["X-Idempotency-Key"] = key
        with TestClient(parent) as client:
            r = client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool_name, "arguments": {}}})
            assert r.status_code == 200, r.text
            body = _parse_sse(r.text)
            assert body["result"]["isError"] is True, r.text
            breach = _wait_for_row(
                analytics_rows,
                lambda row: row[1] == ha._TRANSPORT_WAIT_BOUND_EVENT
                and row[2].get("tool_name") == tool_name)
            done = _wait_for_row(
                analytics_rows,
                lambda row: row[1] == ha._TRANSPORT_WAIT_BOUND_OUTCOME_EVENT
                and row[2].get("tool_name") == tool_name)
        assert breach and done, analytics_rows
        org_used = breach[0][0]
        expected_fp = (ma.wait_bound_idempotency_fingerprint(
            org_used, "/mcp", key) if keyed else "")
        assert breach[0][2]["idempotency_fingerprint"] == expected_fp
        assert done[0][2]["idempotency_fingerprint"] == expected_fp
        if keyed:
            assert expected_fp and expected_fp != key
            assert key not in json.dumps(breach[0][2])
            assert key not in json.dumps(done[0][2])
    finally:
        with contextlib.suppress(Exception):
            ms.mcp.local_provider.remove_tool(tool_name)
        ms._pending_mcp_wait_bound.clear()
        ms._pending_mcp_wait_bound_telemetry.clear()
        ha._pending_wait_bound_telemetry.clear()


def test_unkeyed_mcp_and_rest_fingerprints_are_empty_not_raw_args():
    # No header -> empty fingerprint, never a hash of client arguments.
    assert ma.idempotency_key_from_scope({"headers": []}) == ""
    assert ma.wait_bound_idempotency_fingerprint("org", "tool", "") == ""
    scope = {"headers": [(b"x-idempotency-key", b"  raw-key  ")]}
    assert ma.idempotency_key_from_scope(scope) == "raw-key"
    fp = ma.wait_bound_idempotency_fingerprint("org", "tool", "raw-key")
    assert fp and fp != "raw-key" and "raw-key" not in fp


@pytest.mark.asyncio
async def test_the_health_endpoint_carries_the_outcome_channel(monkeypatch):
    monitoring.record_wait_bound_outcome("mcp", "landed", tool="probe_13173")
    body = await ha.health()
    assert "wait_bound_outcomes" in body
    channel = body["wait_bound_outcomes"]
    assert set(channel["by_outcome"]) == {"landed", "failed", "cancelled"}
    assert channel["by_outcome"]["landed"] >= 1
    assert "probe_13173" in channel["by_tool"]
    assert body["status"] in {"ok", "degraded"}
