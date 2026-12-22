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
    join the workers. On a failed saturation this helper releases the blockers
    itself, so an assertion failure cannot stall executor shutdown.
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

    # Start one task so the loop materialises its default executor, then size
    # the saturation to that executor's actual worker count.
    tasks = []
    try:
        tasks.append(asyncio.create_task(asyncio.to_thread(_block)))
        await asyncio.sleep(0)
        executor = getattr(loop, "_default_executor", None)
        workers = getattr(executor, "_max_workers", None)
        if not isinstance(workers, int) or workers < 1:
            workers = min(32, (os.cpu_count() or 1) + 4)
        for _ in range(max(0, workers - 1)):
            tasks.append(asyncio.create_task(asyncio.to_thread(_block)))
            # Let the new task reach `run_in_executor` and submit before the next.
            await asyncio.sleep(0)
        deadline = loop.time() + 4.0
        while started < workers and loop.time() < deadline:
            await asyncio.sleep(0.01)
        saturated = started == workers
        if not saturated:
            release.set()
        return release, tasks, saturated
    except BaseException:
        # Cancellation/error before the caller's try/finally exists: free the
        # blocker threads so `asyncio.run` shutdown cannot join them for 30s.
        release.set()
        raise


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
        try:
            assert saturated, "could not occupy the default executor for the probe"
            # 1. The MCP graph lookup rides the auth control-plane pool.
            org_token = mcp_auth._current_org_id.set(ORG_A)
            stack = contextlib.ExitStack()
            try:
                await asyncio.wait_for(
                    mcp_server._resolve_graph_argument("g_fund_a", stack),
                    timeout=5.0,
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
            await asyncio.wait_for(
                mcp_server._flush_mcp_telemetry(), timeout=5.0)
            assert telemetry_written.is_set(), "telemetry write never ran"
            assert telemetry_writes[-1][1] == "mcp_tool_call"

            # 3. volunteer_context returns healthy and closes its SDK.
            result = await asyncio.wait_for(
                ha_mod.volunteer_context(body, {"org_id": ORG_A}), timeout=5.0)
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

    real_daemon_worker = monitoring.daemon_worker

    def _saturate_volunteer(name, *a, **k):
        if name == "tortoise-volunteer":
            return _SaturatedWorker()
        return real_daemon_worker(name, *a, **k)

    monkeypatch.setattr(monitoring, "daemon_worker", _saturate_volunteer)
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
    """The auth pool refusing the lookup stays a designed, retryable refusal."""
    from tortoise import mcp_client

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
        assert message.startswith(
            mcp_auth._REFUSAL_GRAPH_LOOKUP_POOL_SATURATED_MESSAGE), message
        assert "Retry after" in message and "not executed" in message, message
        assert "wait budget was exceeded" not in message, message
        assert mcp_client.refusal_message(message) == message, (
            "the backlog refusal must stay classified as a designed refusal, "
            "not a server crash")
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
    orig_cap = proj_mod._SHARED_SERVER_CLIENTS_CAP
    try:
        def _open(i: int):
            return proj_mod.FalkorProjection(
                host="shared-fake-16416", port=6379, password="pw",
                graph_name=f"test_16416_shared_{i}",
                skip_health_check=True, ensure_indexes=False)

        # Control half: an OWN-client projection still registers its atexit
        # close (cap 0 makes the cache refuse to publish a shared client).
        # Warm once first: `weakref.finalize` registers its own process-wide
        # atexit hook on first use, so the delta is stable only afterwards.
        monkeypatch.setattr(proj_mod, "_SHARED_SERVER_CLIENTS_CAP", 0)
        try:
            warm = _open(998)
            warm.close()
            before_owned = atexit._ncallbacks()
            owned = _open(999)
            try:
                assert owned._db_shared is False
                assert atexit._ncallbacks() == before_owned + 1, (
                    "a non-shared projection must still register its atexit close")
            finally:
                owned.close()
        finally:
            monkeypatch.setattr(
                proj_mod, "_SHARED_SERVER_CLIENTS_CAP", orig_cap)

        before_first = atexit._ncallbacks()
        hook_was_registered = proj_mod._EXIT_HOOK_REGISTERED
        first = _open(0)
        assert first._db_shared is True
        assert proj_mod._EXIT_HOOK_REGISTERED is True, (
            "the shared pool's one process-exit hook was never registered")
        expected_first = before_first if hook_was_registered else before_first + 1
        assert atexit._ncallbacks() == expected_first, (
            "the first shared open registered the wrong number of exit hooks")
        baseline = atexit._ncallbacks()

        opened = []
        for i in range(1, 16):
            proj = _open(i)
            assert proj._db_shared is True
            opened.append(proj)

        assert atexit._ncallbacks() == baseline, (
            "a shared projection registered a per-open atexit callback — "
            f"expected {baseline}, got {atexit._ncallbacks()}")
        assert len(built) == 3, "shared opens rebuilt the connection"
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
    monkeypatch.setattr(proj_mod, "_FALKORDB_VERSION_CACHE", {})
    db_path = str(tmp_path / "t.db")
    proj = proj_mod.FalkorProjection(
        db_path,
        graph_name="test_16416_catalogue_once",
        allow_nonstandard_path=True,
    )
    reopened = None
    reopened_after_drop = None
    try:
        # The retirement pass ran on the constructor path (placement disabled),
        # so the steady state really IS the FTS-retired state.
        marker = proj.g.query(
            "MATCH (m:Meta {key:$k}) RETURN m.v",
            params={"k": graph_text_index.RETIRED_MARKER_KEY},
        ).result_set
        assert marker, "the FTS retirement marker was never minted"

        # Steady state: each further setup probes the catalogue exactly once
        # (retirement pass and schema probe share that one read).
        for attempt in range(2):
            calls.clear()
            proj._ensure_indexes()
            indexes_reads = [c for c in calls if c == "CALL db.indexes()"]
            assert len(indexes_reads) == 1, (
                f"setup {attempt + 2} read the catalogue {len(indexes_reads)} "
                f"times: {indexes_reads}")

        # A fresh open on the UNCHANGED graph must also cost exactly one
        # catalogue read (the per-open steady state).
        proj.close()
        calls.clear()
        reopened = proj_mod.FalkorProjection(
            db_path,
            graph_name="test_16416_catalogue_once",
            allow_nonstandard_path=True,
        )
        opened_reads = [c for c in calls if c == "CALL db.indexes()"]
        assert len(opened_reads) == 1, (
            f"a fresh steady-state open read the catalogue "
            f"{len(opened_reads)} times: {opened_reads}")

        # Drop a REQUIRED index on the same graph, wait for the async drop to
        # be visible, then open another NEW projection: it must observe the
        # changed catalogue and rebuild the index (proving no process-wide
        # schema cache — #4465), not read "already current" from memory.
        from tests._index_settle import (
            index_kind_absent,
            index_kind_present,
            index_rows_after_settle,
        )

        reopened.g.query("DROP INDEX ON :Point(lastDreamedAt)")
        index_rows_after_settle(
            reopened,
            until=lambda rows: index_kind_absent(
                rows, "Point", "lastDreamedAt", "RANGE"),
        )
        reopened.close()
        calls.clear()
        reopened_after_drop = proj_mod.FalkorProjection(
            db_path,
            graph_name="test_16416_catalogue_once",
            allow_nonstandard_path=True,
        )
        recreated = [c for c in calls if "lastDreamedAt" in c and
                     "CREATE INDEX" in c]
        assert recreated, (
            "a fresh open reused a stale schema answer instead of observing "
            f"the dropped index: {calls}")
        rows_after = reopened_after_drop.g.query(
            "CALL db.indexes()").result_set
        assert index_kind_present(
            rows_after, "Point", "lastDreamedAt", "RANGE"), (
            "the reopened setup did not restore :Point(lastDreamedAt)")
    finally:
        for p in (proj, reopened, reopened_after_drop):
            if p is None:
                continue
            with contextlib.suppress(Exception):
                p.db.select_graph(p.graph_name).delete()
            p.close()


def test_retire_invalidates_rows_on_drop_and_unreadable_catalogue_fails_closed(
        monkeypatch):
    """A DROP makes setup re-read the catalogue; unreadable fails closed."""
    from tortoise import graph_text_index
    from tortoise import projection as proj_mod

    monkeypatch.setattr(graph_text_index, "enabled", lambda: False)

    class _Result:
        def __init__(self, rows):
            self.result_set = rows

    class _IntegrationGraph:
        def __init__(self, *, unreadable: bool = False) -> None:
            self.unreadable = unreadable
            self.fts = {"Point", "Event", "Subject", "Object", "Source"}
            self.markers: dict[str, bool] = {}
            self.queries: list[str] = []

        def query(self, cypher, params=None, timeout=None):
            self.queries.append(cypher)
            if "RETURN m.v" in cypher:
                return _Result([(True,)] if self.markers.get(
                    (params or {}).get("k")) else [])
            if "CALL db.indexes()" in cypher:
                if self.unreadable:
                    raise RuntimeError("catalogue unavailable")
                rows = [
                    [label, [prop], {prop: [kind]}]
                    for label, prop, kind in
                    proj_mod.FalkorProjection._REQUIRED_RANGE_INDEXES
                ]
                rows.extend(
                    [label, ["content"], {"content": ["FULLTEXT"]}]
                    for label in sorted(self.fts))
                return _Result(rows)
            if "MERGE (m:Meta" in cypher:
                self.markers[(params or {}).get("k")] = True
                return _Result([])
            if "DELETE m" in cypher:
                self.markers.pop((params or {}).get("k"), None)
                return _Result([])
            if "fulltext.drop" in cypher:
                if self.unreadable:
                    raise RuntimeError("Procedure not found")
                for label in list(self.fts):
                    if f"('{label}')" in cypher:
                        self.fts.discard(label)
                        return _Result([])
                raise RuntimeError("ERR no such index")
            return _Result([])

        def ro_query(self, cypher, params=None, timeout=None):
            return self.query(cypher, params=params, timeout=timeout)

    proj = object.__new__(proj_mod.FalkorProjection)
    proj._falkordb_version = (4, 18, 3)
    proj._is_embedded = True
    proj._vector_index_api = None
    proj._vector_indexed_labels = None
    proj._vector_indexed_served_labels = None
    graph = _IntegrationGraph()
    proj.g = graph
    proj._ensure_indexes_declared()
    index_reads = [q for q in graph.queries if q == "CALL db.indexes()"]
    assert len(index_reads) == 2, (
        "a retirement DROP must force a second catalogue read for the schema "
        f"probe, got {index_reads}")
    assert not graph.fts, "the declared fulltext indexes were not retired"
    assert not [q for q in graph.queries
                if q.startswith("CREATE INDEX") or "CREATE FULLTEXT" in q], (
        "the post-drop schema decision took the full sweep instead of reusing "
        "the re-read catalogue")
    assert all(
        "FULLTEXT" not in str(row[2])
        for row in (proj._index_catalogue_rows or ())
    ), "the schema probe used pre-drop rows"

    # Unreadable catalogue: retirement answers None and the setup forwards that
    # None to the schema probe (fail-closed) instead of re-reading the broken
    # engine.
    blind = _IntegrationGraph(unreadable=True)
    proj.g = blind
    before_unreadable = len([
        q for q in blind.queries if q == "CALL db.indexes()"])
    assert proj._schema_is_current(catalogue_rows=None) is False
    assert proj._index_catalogue_rows is None
    after_unreadable = len([
        q for q in blind.queries if q == "CALL db.indexes()"])
    assert after_unreadable == before_unreadable, (
        "_schema_is_current(None) issued a doomed catalogue read")

    real_schema_is_current = proj._schema_is_current
    seen_catalogue_args = []

    def _schema_spy(catalogue_rows=proj_mod._UNSET_CATALOGUE_ROWS):
        seen_catalogue_args.append(catalogue_rows)
        return real_schema_is_current(catalogue_rows=catalogue_rows)

    proj._schema_is_current = _schema_spy
    proj._ensure_indexes_declared()
    assert seen_catalogue_args == [None], (
        "an unreadable catalogue must be forwarded as None to the schema "
        f"probe, got {seen_catalogue_args}")
    assert proj._index_catalogue_rows is None


def test_telemetry_flush_spans_event_loops_and_backlog_refusal_is_swallowed(
        monkeypatch):
    """A pending telemetry write survives its submit loop closing; refusal is silent."""
    import tortoise.hosted_api as ha_mod

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def _record(org_id, event_name, properties=None):
        started.set()
        release.wait(10.0)
        finished.set()

    monkeypatch.setattr(ha_mod, "_track_analytics_event", _record)

    async def _emit_and_wait():
        mcp_server._emit_mcp_tool_call_telemetry(
            ORG_A, "tortoise_status", "ok", 1, None, 0)
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "telemetry write never started"

    # Loop A schedules a write that is still in flight when A closes.
    asyncio.run(_emit_and_wait())
    assert mcp_server._pending_telemetry, "the pending write was not tracked"

    async def _flush_on_loop_b():
        flush_task = asyncio.create_task(mcp_server._flush_mcp_telemetry())
        try:
            # Still blocked on the worker: flush must be WAITING, not returning
            # early off an already-cleared pending set.
            await asyncio.sleep(0.1)
            assert not flush_task.done(), (
                "flush returned before the blocked write completed")
            assert mcp_server._pending_telemetry, "pending entry vanished"
            release.set()
            await asyncio.wait_for(flush_task, timeout=5.0)
        finally:
            release.set()
            if not flush_task.done():
                flush_task.cancel()
                with contextlib.suppress(BaseException):
                    await flush_task

    # Loop B drains the same pending entry (the concurrent future, not a
    # loop-bound asyncio future from A).
    asyncio.run(_flush_on_loop_b())
    assert finished.is_set(), "flush returned before the write completed"
    assert not mcp_server._pending_telemetry

    class _SaturatedWorker:
        def submit(self, fn):
            fut: concurrent.futures.Future = concurrent.futures.Future()
            fut.set_exception(
                monitoring._WorkerBacklogFull("telemetry backlog full"))
            return fut

    real_worker = monitoring.control_plane_worker
    monkeypatch.setattr(
        monitoring, "control_plane_worker",
        lambda pool="auth": (_SaturatedWorker() if pool == "telemetry"
                             else real_worker(pool)))

    async def _emit_refused():
        mcp_server._emit_mcp_tool_call_telemetry(
            ORG_A, "tortoise_status", "ok", 1, None, 0)
        await asyncio.wait_for(
            mcp_server._flush_mcp_telemetry(), timeout=5.0)
        assert not mcp_server._pending_telemetry

    asyncio.run(_emit_refused())


def test_volunteer_pool_runs_concurrent_reads(monkeypatch):
    """Volunteer reads run concurrently even with the default executor busy."""
    import tortoise.hosted_api as ha_mod

    monkeypatch.setattr(ha_mod, "_require_scope", lambda *a, **k: None)
    monkeypatch.setattr(ha_mod, "_volunteer_slo_enforced", lambda: False)
    barrier = threading.Barrier(2, timeout=5.0)

    class _FakeSDK:
        def __init__(self):
            self.closed = []

        def _volunteer_context(self, *args, **kwargs):
            barrier.wait()
            return {
                "pointers": [], "why": [], "surfaced": [],
                "block": "", "degraded_reason": None,
            }

        def close(self):
            self.closed.append(1)

    sdk = _FakeSDK()
    monkeypatch.setattr(ha_mod, "_data_sdk", lambda org: sdk)
    body = ha_mod.VolunteerContextRequest(
        window=[ha_mod.VolunteerTurnRequest(role="user", content="hi")],
        intent="manual",
    )

    async def _run():
        release, blockers, saturated = await _saturate_default_executor()
        try:
            assert saturated, "could not occupy the default executor for the probe"
            return await asyncio.gather(
                ha_mod.volunteer_context(body, {"org_id": ORG_A}),
                ha_mod.volunteer_context(body, {"org_id": ORG_A}),
            )
        finally:
            release.set()
            await asyncio.wait_for(
                asyncio.gather(*blockers, return_exceptions=True), timeout=5.0)

    r1, r2 = asyncio.run(asyncio.wait_for(_run(), timeout=8.0))
    assert r1["degraded_reason"] is None
    assert r2["degraded_reason"] is None
    assert len(sdk.closed) == 2
