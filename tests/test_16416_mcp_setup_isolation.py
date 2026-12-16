"""#16416 — MCP setup starvation and the per-open projection leaks.

Three behaviours, tested at the coarsest sensible grain:

1. **Isolation from the loop's shared default executor.** ``asyncio.to_thread``
   runs on Python's default ``ThreadPoolExecutor`` (``min(32, cpu+4)`` = 8 on
   the hosted box). Slow in-process embed encodes in ``volunteer_context``
   parked every thread there and starved the MCP graph lookup (and telemetry),
   which was then clamped to a 0 s setup budget. With the default executor
   fully occupied, the graph lookup, telemetry flush, and volunteer read must
   all still complete on their dedicated daemon pools.
2. **Volunteer backlog refusal degrades cleanly.** A saturated dedicated pool
   refuses the submission; the handler closes its SDK and returns the
   documented fail-open degraded timeout (never raises, never hangs).
3. **No unbounded per-open lifecycle registrations or catalogue reads.** A
   shared connection owns its pool at process exit (no per-projection
   ``atexit`` callback growth), and a steady-state setup with graph fulltext
   placement retired issues ONE ``CALL db.indexes()`` per open while still
   re-reading on every subsequent open (zero cross-open schema caching — #4465).
"""
from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import os
import threading

import pytest
from fastmcp.exceptions import ToolError

from tortoise import mcp_auth, mcp_server, monitoring


ORG_A = "org_a"
OWN_ROWS = [
    {
        "graph_id": "default",
        "org_id": ORG_A,
        "name": "default",
        "kind": "default",
        "namespace": f"org_{ORG_A}",
        "status": "active",
    },
    {
        "graph_id": "g_fund_a",
        "org_id": ORG_A,
        "name": "Fund A / Research",
        "kind": "custom",
        "namespace": f"org_{ORG_A}_g_fund_a",
        "status": "active",
    },
]


async def _saturate_default_executor():
    """Occupy every thread of the loop's default executor until released.

    Returns ``(release, tasks, saturated)``. ``release.set()`` frees the pool;
    callers must do it in a ``finally`` so the loop's executor shutdown can
    join the workers.
    """
    loop = asyncio.get_running_loop()
    release = threading.Event()
    lock = threading.Lock()
    started = 0

    def _block() -> None:
        nonlocal started
        with lock:
            started += 1
        release.wait(30.0)

    workers = min(32, (os.cpu_count() or 1) + 4)
    tasks = []
    for _ in range(workers):
        tasks.append(asyncio.create_task(asyncio.to_thread(_block)))
        # Let the new task reach `run_in_executor` and submit before the next.
        await asyncio.sleep(0)
    deadline = loop.time() + 5.0
    while started < workers and loop.time() < deadline:
        await asyncio.sleep(0.01)
    return release, tasks, started == workers


def test_setup_seams_are_isolated_from_the_default_executor(monkeypatch):
    """Graph lookup, telemetry flush and volunteer read survive saturation."""
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: OWN_ROWS)

    telemetry_writes = []
    telemetry_written = threading.Event()

    def _record_analytics(org_id, event_name, properties=None):
        telemetry_writes.append((org_id, event_name, properties))
        telemetry_written.set()

    monkeypatch.setattr(ha_mod, "_track_analytics_event", _record_analytics)
    monkeypatch.setattr(ha_mod, "_require_scope", lambda *a, **k: None)
    monkeypatch.setattr(ha_mod, "_volunteer_slo_enforced", lambda: False)

    class _FakeSDK:
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def _volunteer_context(self, window, *args, **kwargs):
            self.calls += 1
            return {
                "pointers": [],
                "why": [],
                "surfaced": [],
                "block": "",
                "degraded_reason": None,
            }

        def close(self) -> None:
            self.closed = True

    fake_sdk = _FakeSDK()
    monkeypatch.setattr(ha_mod, "_data_sdk", lambda org: fake_sdk)
    body = ha_mod.VolunteerContextRequest(
        window=[ha_mod.VolunteerTurnRequest(role="user", content="hello")],
        intent="manual",
    )

    async def _run() -> None:
        release, blockers, saturated = await _saturate_default_executor()
        assert saturated, "could not occupy the default executor for the probe"
        try:
            # 1. The MCP graph lookup rides the auth control-plane pool.
            org_token = mcp_auth._current_org_id.set(ORG_A)
            stack = contextlib.ExitStack()
            try:
                await asyncio.wait_for(
                    mcp_server._resolve_graph_argument("g_fund_a", stack),
                    timeout=2.0,
                )
                assert mcp_auth._current_graph_id.get() == "g_fund_a"
            finally:
                stack.close()
                mcp_auth._current_graph_id.set(None)
                mcp_auth._current_graph_namespace.set(None)
                mcp_auth._current_org_id.reset(org_token)

            # 2. Telemetry schedules and drains off the saturated executor.
            mcp_server._emit_mcp_tool_call_telemetry(
                ORG_A, "tortoise_status", "ok", 4, None, 0)
            await asyncio.wait_for(mcp_server._flush_mcp_telemetry(), timeout=2.0)
            assert telemetry_written.is_set(), "telemetry write never ran"
            assert telemetry_writes[-1][1] == "mcp_tool_call"

            # 3. volunteer_context returns healthy and closes its SDK.
            result = await asyncio.wait_for(
                ha_mod.volunteer_context(body, {"org_id": ORG_A}), timeout=2.0)
            assert result["degraded_reason"] is None
            assert fake_sdk.calls == 1
            assert fake_sdk.closed is True
        finally:
            release.set()
            await asyncio.wait_for(
                asyncio.gather(*blockers, return_exceptions=True), timeout=5.0)

    asyncio.run(_run())


def test_volunteer_backlog_refusal_degrades_and_closes_sdk(monkeypatch):
    """A saturated dedicated pool degrades to timeout, never raises or hangs."""
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(ha_mod, "_require_scope", lambda *a, **k: None)
    monkeypatch.setattr(ha_mod, "_volunteer_slo_enforced", lambda: False)

    class _FakeSDK:
        def __init__(self) -> None:
            self.closed = False

        def _volunteer_context(self, *args, **kwargs):
            raise AssertionError("the refused submission must never run")

        def close(self) -> None:
            self.closed = True

    fake_sdk = _FakeSDK()
    monkeypatch.setattr(ha_mod, "_data_sdk", lambda org: fake_sdk)

    class _SaturatedWorker:
        def submit(self, fn):
            fut: concurrent.futures.Future = concurrent.futures.Future()
            fut.set_exception(
                monitoring._WorkerBacklogFull("tortoise-volunteer backlog full"))
            return fut

    monkeypatch.setattr(
        monitoring, "daemon_worker",
        lambda *a, **k: _SaturatedWorker())
    body = ha_mod.VolunteerContextRequest(
        window=[ha_mod.VolunteerTurnRequest(role="user", content="hello")],
        intent="manual",
    )
    result = asyncio.run(
        asyncio.wait_for(
            ha_mod.volunteer_context(body, {"org_id": ORG_A}), timeout=2.0))
    assert result["degraded_reason"] == "timeout"
    assert result["pointers"] == []
    assert fake_sdk.closed is True


def test_graph_lookup_backlog_refusal_is_a_retryable_tool_error(monkeypatch):
    """The auth pool refusing the lookup answers the wait-bound vocabulary."""
    monkeypatch.setattr(mcp_auth, "reachable_graph_rows", lambda org_id: OWN_ROWS)

    class _SaturatedWorker:
        def submit(self, fn):
            fut: concurrent.futures.Future = concurrent.futures.Future()
            fut.set_exception(
                monitoring._WorkerBacklogFull("auth backlog full"))
            return fut

    real_worker = monitoring.control_plane_worker
    monkeypatch.setattr(
        monitoring, "control_plane_worker",
        lambda pool="auth": (_SaturatedWorker() if pool == "auth"
                             else real_worker(pool)))

    org_token = mcp_auth._current_org_id.set(ORG_A)

    async def _run():
        stack = contextlib.ExitStack()
        try:
            await mcp_server._resolve_graph_argument("g_fund_a", stack)
        finally:
            stack.close()

    try:
        with pytest.raises(ToolError) as excinfo:
            asyncio.run(_run())
        message = str(excinfo.value)
        assert "wait budget" in message and "Retry after" in message, message
        assert "not executed" in message, message
    finally:
        mcp_auth._current_org_id.reset(org_token)


def test_shared_projection_opens_do_not_grow_atexit_callbacks(monkeypatch):
    """Shared projections reuse one pool; only its one exit hook is registered."""
    from tortoise import projection as proj_mod

    class _FakeGraph:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            self.closed = False

        def select_graph(self, name: str):
            return _FakeGraph(name)

        def close(self) -> None:
            self.closed = True

    built = []

    def _factory(base, *args, **kwargs):
        client = _FakeClient(*args, **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(proj_mod, "guarded_client", _factory)
    proj_mod.reset_shared_server_clients()
    try:
        def _open(i: int):
            return proj_mod.FalkorProjection(
                host="shared-fake-16416", port=6379, password="pw",
                graph_name=f"test_16416_shared_{i}",
                skip_health_check=True, ensure_indexes=False)

        first = _open(0)
        assert first._db_shared is True
        baseline = atexit._ncallbacks()

        opened = []
        for i in range(1, 16):
            proj = _open(i)
            assert proj._db_shared is True
            opened.append(proj)

        assert atexit._ncallbacks() == baseline, (
            "a shared projection registered a per-open atexit callback — "
            f"expected {baseline}, got {atexit._ncallbacks()}")
        assert len(built) == 1, "shared opens rebuilt the connection"
        for proj in [first, *opened]:
            proj.close()
    finally:
        proj_mod.reset_shared_server_clients()


def test_steady_state_setup_with_fts_retired_reads_catalogue_once(
        monkeypatch, tmp_path):
    """One ``CALL db.indexes()`` per steady-state open, re-read on every open."""
    from tortoise import graph_text_index
    from tortoise import projection as proj_mod

    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)

    calls: list[str] = []

    class _RecordingGuardedGraph(proj_mod._GuardedGraph):
        def __init__(self, g, projection):
            super().__init__(g, projection)
            self.calls = calls

        def query(self, cypher, params=None, timeout=None):
            self.calls.append(cypher)
            return super().query(cypher, params=params, timeout=timeout)

        def ro_query(self, cypher, params=None, timeout=None):
            self.calls.append(cypher)
            return super().ro_query(cypher, params=params, timeout=timeout)

    monkeypatch.setattr(proj_mod, "_GuardedGraph", _RecordingGuardedGraph)
    proj = proj_mod.FalkorProjection(
        str(tmp_path / "t.db"),
        graph_name="test_16416_catalogue_once",
        allow_nonstandard_path=True,
    )
    try:
        # Steady state: the graph was built by the constructor. Each further
        # setup must probe the catalogue exactly once (retirement pass and the
        # schema probe share that one read), and must still re-read on the next
        # open — no process-wide schema cache (#4465).
        for attempt in range(2):
            calls.clear()
            proj._ensure_indexes()
            indexes_reads = [c for c in calls if c == "CALL db.indexes()"]
            assert len(indexes_reads) == 1, (
                f"setup {attempt + 2} read the catalogue {len(indexes_reads)} "
                f"times: {indexes_reads}")
    finally:
        with contextlib.suppress(Exception):
            proj.db.select_graph(proj.graph_name).delete()
        proj.close()
