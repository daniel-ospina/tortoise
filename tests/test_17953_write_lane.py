"""Capture isolation, cancellation and bounded recovery for interactive writes."""
from __future__ import annotations

import ast
import asyncio
import threading
from concurrent.futures import wait
from pathlib import Path

from tests.test_14919_rest_ingest import sb  # noqa: F401
from tortoise import monitoring as mon


def test_only_interactive_handlers_submit_to_write_lane():
    # Include direct submissions and the REST wrapper, even from new helpers.
    root = Path(mon.__file__).parent
    violations = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "_write_offload" not in source and '"write"' not in source and "'write'" not in source:
            continue
        for owner in ast.parse(source).body:
            handler = getattr(owner, "name", None) if path == root / "hosted_api.py" else None
            for node in ast.walk(owner):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name == "_write_offload":
                    op = next((getattr(k.value, "value", "") for k in node.keywords if k.arg == "op"), "")
                    if (handler in {"create_object", "create_subject", "create_point"}
                            and op in {f"write.{handler}", "write.create_point.idem_open",
                                       "write.create_point.idem_lookup", "write.create_point.idem_acquire",
                                       "write.create_point.idem_release"}):
                        continue
                elif ((name == "control_plane_worker" and node.args
                       and getattr(node.args[0], "value", None) == "write")
                      or any(k.arg == "pool" and getattr(k.value, "value", None) == "write"
                             for k in node.keywords)):
                    if handler == "_write_offload":
                        continue
                else:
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
        age = mon.write_pool_snapshot()["oldest_in_flight_s"]
        reserve_started.set()
        assert release_reserve.wait(10)
        return age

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
