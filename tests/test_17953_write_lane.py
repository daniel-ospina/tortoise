"""Capture isolation, cancellation and bounded recovery for interactive writes."""
from __future__ import annotations

import ast
import asyncio
import threading
import time
from concurrent.futures import wait
from pathlib import Path

from tests.test_14919_rest_ingest import sb  # noqa: F401
from tortoise import monitoring as mon


def test_only_interactive_handlers_submit_to_write_lane():
    # Include direct submissions and the REST wrapper, even from new helpers.
    root = Path(mon.__file__).parent
    # Dynamic pool arguments are restricted to the shared dispatch seams.
    # Exercise the two MCP capture routes through the real dispatcher below.
    forwarders = {
        "monitoring.py": {"run_control_plane_call", "submit_control_plane_best_effort"},
        "hosted_api.py": {"_cp_offload", "_read_offload", "_owned_free_org_ids", "_assert_free_org_allowance"},
    }
    dispatch = {"control_plane_worker", "run_control_plane_call", "reawait_control_plane_call",
                "submit_control_plane_best_effort", "_cp_offload", "_read_offload",
                "_owned_free_org_ids", "_assert_free_org_allowance"}
    violations = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not any(symbol in source for symbol in dispatch | {"_write_offload", '"write"', "'write'"}):
            continue
        for owner in ast.parse(source).body:
            handler = getattr(owner, "name", None)
            hosted = path == root / "hosted_api.py"
            capture_selectors = set()
            if path == root / "mcp_server.py" and handler == "_install_mcp_write_lane_bulkhead":
                for assignment in ast.walk(owner):
                    match assignment:
                        case ast.Assign(targets=targets, value=ast.IfExp(
                            body=ast.Constant(value="mcp-capture"),
                            orelse=ast.Constant(value="write"),
                        )):
                            capture_selectors.update(t.id for t in targets if isinstance(t, ast.Name))
            for node in ast.walk(owner):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                kwargs = {kw.arg: kw.value for kw in node.keywords}
                if name == "_write_offload":
                    op = getattr(kwargs.get("op"), "value", None)
                    if (hosted and handler in {"create_object", "create_subject", "create_point",
                                               "post_talking_point_outcome"}
                            and op in {f"write.{handler}", "write.create_point.idem_open",
                                       "write.create_point.idem_lookup", "write.create_point.idem_acquire",
                                       "write.create_point.idem_release"}):
                        continue
                else:
                    pool = (node.args[0] if name == "control_plane_worker" and node.args
                            else kwargs.get("pool"))
                    if pool is None:
                        continue
                    if isinstance(pool, ast.Constant):
                        if pool.value != "write" or (hosted and handler == "_write_offload"):
                            continue
                    elif (name not in dispatch or handler in forwarders.get(str(path.relative_to(root)), ())
                          or (isinstance(pool, ast.Name) and pool.id in capture_selectors)):
                        continue
                violations.append(f"{path.name}:{node.lineno}")
    assert not violations, violations


def test_cancelled_backlog_frees_slots_and_notifies_waiters():
    pool = mon._SingleSlotWorker("cancel-backlog", max_backlog=1)
    started, release = threading.Event(), threading.Event()
    seen = []
    pool.submit(lambda: (started.set(), release.wait(5)))
    try:
        assert started.wait(2)
        for _ in range(128):
            queued = pool.submit(lambda: seen.append("cancelled"))
            assert queued.cancel()
            assert not wait([queued], timeout=0).not_done
        live = pool.submit(lambda: seen.append("live"))
        assert not live.done()
        assert isinstance(pool.submit(lambda: None).exception(timeout=0), mon._WorkerBacklogFull)
        assert not pool.drain(timeout=0)
    finally:
        release.set()
        assert pool.drain(timeout=2)
    assert seen == ["live"]


def _assert_health_under_contention(client, lock):
    # Warm the HTTP route before timing just the contended request.
    assert client.get("/health").json()["write_pool"] is not None
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with lock:
            held.set()
            release.wait(0.4)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert held.wait(2)
        start = time.monotonic()
        response = client.get("/health")
        elapsed = time.monotonic() - start
        assert response.status_code == 200
        assert elapsed < 0.1
        assert response.json()["write_pool"] is None
        # The route also masks exceptions, so check the snapshot itself.
        assert mon.write_pool_snapshot() is None
    finally:
        release.set()
        holder.join()


def test_health_registry_contention(sb):  # noqa: F811
    client, _ = sb
    _assert_health_under_contention(client, mon._DAEMON_WORKERS_LOCK)


def test_health_queue_contention(sb):  # noqa: F811
    client, _ = sb
    worker = mon.control_plane_worker("write")
    _assert_health_under_contention(client, worker._queue.changed)


def test_stalled_write_pool_recovers_once_and_reports_health(monkeypatch):
    from tortoise import hosted_api as api

    name = "test-wedged-writes"
    monkeypatch.setattr(mon, "CONTROL_PLANE_WRITE_WORKER_NAME", name)
    monkeypatch.setattr(mon, "CONTROL_PLANE_WRITE_TIMEOUT_S", 0.3)
    monkeypatch.setattr(mon, "_DAEMON_WORKERS", {})

    def health():
        return asyncio.run(api.health())["write_pool"]

    assert health()["busy"] == 0
    assert name not in mon._DAEMON_WORKERS
    pool = mon.control_plane_worker("write")
    width = mon.CONTROL_PLANE_WRITE_WORKERS
    barrier = threading.Barrier(width + 1)
    release = threading.Event()
    completed = []

    def commit(i):
        barrier.wait(timeout=5)
        assert release.wait(20)
        completed.append(i)

    reserve_started, release_reserve = threading.Event(), threading.Event()

    def hold_reserve():
        snapshot = mon.write_pool_snapshot()
        assert snapshot is not None
        reserve_started.set()
        assert release_reserve.wait(10)
        return snapshot["oldest_in_flight_s"]

    originals = [pool.submit(lambda i=i: commit(i)) for i in range(width)]
    try:
        barrier.wait(timeout=5)
        # Hold the reserve too so the health read cannot race the deadline.
        reserve = pool.submit(hold_reserve)
        assert reserve_started.wait(3)
        assert pool.submit(lambda: None).cancel()
        queued = pool.submit(lambda: "next")
        busy = health()
        assert busy["workers"] == width
        assert busy["busy"] == width + 1
        assert busy["queue_depth"] == 1
        assert busy["cancelled_queued"] == 0
        assert busy["cancelled_queued_total"] == 1
        assert not queued.done()
        release_reserve.set()
        assert reserve.result(timeout=2) >= mon.CONTROL_PLANE_WRITE_TIMEOUT_S
        assert queued.result(timeout=2) == "next"
        assert health()["oldest_in_flight_s"] >= mon.CONTROL_PLANE_WRITE_TIMEOUT_S
        for _ in range(20):
            assert asyncio.run(api._write_offload(lambda: 42, op="test.write", timeout=1)) == 42
        assert len([t for t in threading.enumerate() if t.name.startswith(name)]) <= width + 1
        assert all(f.running() for f in originals)
    finally:
        release_reserve.set()
        release.set()
        assert pool.drain(timeout=3)
    assert sorted(completed) == list(range(width))
    idle = health()
    assert idle["busy"] == idle["queue_depth"] == idle["oldest_in_flight_s"] == 0

    def unreadable():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(mon, "write_pool_snapshot", unreadable)
    assert health() is None


def test_mcp_capture_bypasses_interactive_pool(monkeypatch):
    from tortoise import mcp_server as server

    monkeypatch.setattr(server, "_safe", lambda fn: fn())

    def capture(*args, **kwargs):
        return {"worker": threading.current_thread().name}

    monkeypatch.setattr(server, "tortoise_session_capture", capture)
    body = {"conversation": [{"role": "user", "content": "capture"}]}
    for name, args in (("capture_session", body),
                       ("tortoise_write_tool", {"name": " capture_session ", "arguments": body})):
        result = asyncio.run(server.mcp.call_tool(name, args))
        assert "worker" in result.structured_content, result.structured_content
        assert not result.structured_content["worker"].startswith(mon.CONTROL_PLANE_WRITE_WORKER_NAME)


def test_capture_gates_do_not_starve_interactive_writes(sb, monkeypatch):  # noqa: F811
    from tests.test_14919_rest_ingest import _credential
    from tortoise import ep_visibility as ep
    from tortoise import hosted_api as api
    from tortoise.domain_loader import known_kinds

    known_kinds("pointKind")
    client, _ = sb
    monkeypatch.setitem(api.app.dependency_overrides, api.get_current_org, lambda: _credential())
    threads = []

    def deny(event):
        # Dispatch while the permission check still owns its worker. This
        # synchronizes on real overlap without timing the route's cold setup.
        writer = asyncio.run(api._write_offload(
            lambda: threading.current_thread().name, op="test.write"))
        threads.append((threading.current_thread().name, writer))
        return {"action": "deny"}

    previous = ep.get_ep_write_hook()
    ep.set_ep_write_hook(deny)
    try:
        response = client.post("/v1/sessions", json={
            "session_id": "isolated",
            "conversation": [{"role": "user", "content": "ordinary turn"}],
        })
    finally:
        ep.set_ep_write_hook(previous)
    assert response.status_code == 403, response.text
    assert threads
    for checker, writer in threads:
        assert not checker.startswith(mon.CONTROL_PLANE_WRITE_WORKER_NAME)
        assert writer.startswith(mon.CONTROL_PLANE_WRITE_WORKER_NAME)
