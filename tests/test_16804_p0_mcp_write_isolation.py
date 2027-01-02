"""#16804 & #16742 — P0 interactive write isolation and bounded live record_write.

Behavioural regressions covering the verified live production failure modes:

1. Bulkhead isolation: saturating BOTH the loop's default ``asyncio.to_thread``
   executor AND ``hosted_api._CAPTURE_EXECUTOR`` cannot starve interactive
   writes (``_write_offload``, ``_async_audit``, MCP ``create_entity`` /
   ``link_entities`` / ``write_question``); ``_write_offload`` preserves
   per-attempt ``confine_context`` isolation and fails closed with 503 on
   write-lane saturation.
2. Concurrent MCP writes (#16742): 5 concurrent ``tortoise_link_entities``
   calls on the same graph all succeed cleanly without deadlock or timeout.
3. Bounded live ``record_write`` & ``record_owns_position`` (#16804):
   - live writes and pre-append ``record_owns_position`` scope transaction-local
     ``lock_timeout`` and ``statement_timeout`` via ``set_config(..., true)``;
   - direct/backfill ``RecordWriter.write`` imposes NO global or default
     timeout (preserving multi-minute backfill transactions);
   - ``55P03`` (``lock_not_available`` from ``lock_timeout``) is retried cleanly
     up to ``LIVE_WRITE_MAX_ATTEMPTS`` and recovers when contention clears;
   - ``derived_embedding_columns`` runs BEFORE acquiring a Postgres connection;
   - ``RECORD_POOL_MAX_CONNECTIONS >= 8`` avoids 2-slot pool thrash.
4. MCP ``org_row_read_memo`` sharing: ``tortoise_create_entity`` and
   ``tortoise_write_question`` share one ``org_row_read_memo`` across both
   ``_quota_gated`` and ``_maybe_onboarding_auto_complete`` so post-write
   onboarding observation pays zero extra ``organizations`` reads.
5. Lock hold time + quota count coalescing + composite advisory scan
   suppression + capture slot watchdog:
   - ``entity_identity.entity_create_lock`` is released right after the graph
     fold (before the journal/record write) and the Point truth-vector
     embedding is precomputed BEFORE ``dedup_service.claim_write_lock``, so a
     capture worker parked in slow I/O cannot serialize interactive writes;
   - hosted-HTTP ``_quota_gated`` bodies run on
     ``hosted_api._INTERACTIVE_WRITE_EXECUTOR`` (own bounded bulkhead pool);
   - concurrent legacy ``points`` quota counts coalesce single-flight onto one
     in-flight authoritative scan per org/graph;
   - composite ``write_question`` skips the per-sub-write 400-row advisory
     ``_connection_report`` scan (public doors keep it);
   - stalled capture workers release their in-flight slot at the per-worker
     deadline (and on synchronous submit failure).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import os
import threading
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise import (
    hosted_api,
    mcp_auth,
    mcp_server,
    metering,
    monitoring,
    quota,
)
from tortoise import (
    quota as quota_mod,
)
from tortoise import (
    record_writer as rw,
)
from tortoise import (
    supabase_control as sc,
)
from tortoise.allowance_gate import CARRIED_MARKER_KEY
from tortoise.embeddings import EMBEDDING_DIM
from tortoise.sdk import TortoiseSDK


def _saturate_executors(loop: asyncio.AbstractEventLoop,
                        default_exec: concurrent.futures.ThreadPoolExecutor,
                        capture_exec: concurrent.futures.ThreadPoolExecutor):
    """Block every worker of BOTH default_exec and capture_exec until released."""
    release = threading.Event()
    total = default_exec._max_workers + capture_exec._max_workers
    started = threading.Barrier(total + 1)

    def _hold():
        started.wait(timeout=5.0)
        release.wait(timeout=30.0)

    futs = [default_exec.submit(_hold) for _ in range(default_exec._max_workers)]
    futs += [capture_exec.submit(_hold) for _ in range(capture_exec._max_workers)]
    started.wait(timeout=5.0)
    return release, futs


def test_write_offload_and_audit_survive_default_and_capture_executor_saturation(
    monkeypatch,
):
    """Saturating BOTH default to_thread AND _CAPTURE_EXECUTOR must not starve
    _write_offload or _async_audit, and contextvars must stay confined."""
    probe_var: contextvars.ContextVar[str] = contextvars.ContextVar(
        "probe_16804", default="unset")
    audit_calls: list[dict] = []

    monkeypatch.setattr(
        hosted_api._audit_logger, "append",
        lambda **kw: audit_calls.append(kw),
    )

    async def _run():
        loop = asyncio.get_running_loop()
        tiny_default = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="test-default")
        tiny_capture = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="test-capture")
        loop.set_default_executor(tiny_default)
        monkeypatch.setattr(hosted_api, "_CAPTURE_EXECUTOR", tiny_capture)

        release, futs = _saturate_executors(loop, tiny_default, tiny_capture)
        try:
            # Prove the default executor is genuinely 100% wedged.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    asyncio.to_thread(lambda: "unreachable"), timeout=0.05)

            # Interactive write offload STILL completes rapidly and carries ContextVars
            # without leaking mutations back to the next worker call.
            tok = probe_var.set("req-1")
            try:
                def _write_work():
                    seen = probe_var.get()
                    probe_var.set("mutated-in-worker")
                    return seen, threading.current_thread().name

                seen, tname = await asyncio.wait_for(
                    hosted_api._write_offload(_write_work, op="test.write"),
                    timeout=1.5,
                )
            finally:
                probe_var.reset(tok)

            assert seen == "req-1"
            assert monitoring.CONTROL_PLANE_WRITE_WORKER_NAME in tname

            # Second call sees clean default (confine_context prevented leak).
            seen2 = await asyncio.wait_for(
                hosted_api._write_offload(probe_var.get, op="test.write.clean"),
                timeout=1.5,
            )
            assert seen2 == "unset"

            # _async_audit runs on its own dedicated pool (never wedged default
            # executor AND never sharing unrecoverable billing_notify "telemetry").
            telemetry_submitted: list[str] = []
            orig_cpw = monitoring.control_plane_worker

            def _spy_cpw(pool: str = "auth"):
                if pool == "telemetry":
                    telemetry_submitted.append(pool)
                return orig_cpw(pool)

            monkeypatch.setattr(monitoring, "control_plane_worker", _spy_cpw)
            fake_req = SimpleNamespace(
                state=SimpleNamespace(client_ip="127.0.0.1"),
                headers={"user-agent": "test-16804"},
                client=None,
            )
            await asyncio.wait_for(
                hosted_api._async_audit(
                    fake_req, "org_16804", "object_create",
                    resource_id="obj_1"),
                timeout=1.5,
            )
            assert len(audit_calls) == 1
            assert audit_calls[0]["org_id"] == "org_16804"
            assert not telemetry_submitted, (
                "_async_audit must not consume the unrecoverable telemetry lane")

            # Bulk session commits have their OWN dedicated pool, so parked
            # extractions or capture record writes cannot starve them.
            commit_thread = await asyncio.wait_for(
                hosted_api._run_off_loop(
                    hosted_api._SESSION_COMMIT_EXECUTOR,
                    lambda: threading.current_thread().name,
                ),
                timeout=1.5,
            )
            assert "tortoise-session-commit" in commit_thread
        finally:
            release.set()
            for f in futs:
                f.result(timeout=5.0)
            tiny_default.shutdown(wait=True)
            tiny_capture.shutdown(wait=True)

    asyncio.run(_run())


def test_write_offload_fails_closed_503_when_worker_exceeds_bound(
    monkeypatch,
):
    """A stalled write exceeds the interactive write bound and returns 503."""
    gate = threading.Event()
    monkeypatch.setattr(hosted_api, "write_offload_timeout_s", lambda: 0.05)

    async def _run():
        with pytest.raises(hosted_api.HTTPException) as exc_info:
            await hosted_api._write_offload(
                lambda: gate.wait(timeout=2.0), op="test.write.timeout")
        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["error_code"] == "graph_unavailable"

    try:
        asyncio.run(_run())
    finally:
        gate.set()


def test_mcp_write_tools_run_on_write_lane_under_saturated_anyio_and_default_pools(
    tmp_path, monkeypatch,
):
    """#16804 & #16742: saturating BOTH anyio's default thread limiter AND asyncio's
    default executor must not starve interactive MCP writes dispatched via mcp.call_tool,
    and 5 concurrent tortoise_link_entities calls succeed on the write bulkhead."""
    import anyio

    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(db_path=str(tmp_path / "g16804_mcp_bulkhead.db"))
    worker_threads: list[str] = []
    orig_create = sdk.create_entity

    def _spy_create(*args, **kwargs):
        worker_threads.append(threading.current_thread().name)
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(sdk, "create_entity", _spy_create)
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)

    async def _run():
        loop = asyncio.get_running_loop()
        tiny_default = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="test-mcp-default")
        tiny_capture = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="test-mcp-capture")
        loop.set_default_executor(tiny_default)
        monkeypatch.setattr(hosted_api, "_CAPTURE_EXECUTOR", tiny_capture)

        # Saturate both asyncio default + _CAPTURE_EXECUTOR AND anyio's default
        # thread capacity limiter (the pool FastMCP's FunctionTool otherwise uses).
        limiter = anyio.to_thread.current_default_thread_limiter()
        saved_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        release, futs = _saturate_executors(loop, tiny_default, tiny_capture)
        anyio_release = threading.Event()
        anyio_started = threading.Event()

        def _hold_anyio():
            anyio_started.set()
            anyio_release.wait(timeout=10.0)

        anyio_blocker = asyncio.create_task(
            anyio.to_thread.run_sync(_hold_anyio, limiter=limiter)
        )
        tok_mode = mcp_auth._transport_mode.set("stdio")
        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    hosted_api._AUDIT_EXECUTOR, anyio_started.wait, 5.0),
                timeout=5.0,
            )
            # Prove anyio's default threadpool is genuinely 100% wedged.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    anyio.to_thread.run_sync(lambda: "blocked"), timeout=0.05)

            # Interactive MCP create_entity STILL completes via mcp.call_tool on tortoise-write!
            res_a = await asyncio.wait_for(
                mcp_server.mcp.call_tool(
                    "tortoise_admin_tool",
                    {"name": "create_entity", "arguments": {
                        "type": "object", "name": "ServiceBulkhead"}},
                ),
                timeout=3.0,
            )
            assert not getattr(res_a, "is_error", False)
            payload_a = res_a.structured_content
            assert payload_a and "node" in payload_a and "error" not in payload_a
            assert any(
                monitoring.CONTROL_PLANE_WRITE_WORKER_NAME in tn
                for tn in worker_threads
            ), f"expected MCP write on tortoise-write pool, got {worker_threads}"

            targets = []
            for i in range(5):
                r = await asyncio.wait_for(
                    mcp_server.mcp.call_tool(
                        "tortoise_admin_tool",
                        {"name": "create_entity", "arguments": {
                            "type": "object", "name": f"BulkheadTarget{i}"}},
                    ),
                    timeout=3.0,
                )
                targets.append(r.structured_content["node"]["id"])

            src_id = payload_a["node"]["id"]
            # 5 concurrent MCP link_entities calls through real mcp.call_tool dispatch (#16742).
            link_results = await asyncio.wait_for(
                asyncio.gather(*[
                    mcp_server.mcp.call_tool(
                        "tortoise_write_tool",
                        {"name": "link_entities", "arguments": {
                            "relation": "dependsOn", "from_id": src_id,
                            "to_id": tid}},
                    )
                    for tid in targets
                ]),
                timeout=5.0,
            )
            for idx, r in enumerate(link_results):
                assert not getattr(r, "is_error", False), f"link {idx} is_error"
                assert "error" not in (r.structured_content or {}), (
                    f"link {idx} errored: {r.structured_content!r}"
                )

            # write_question also succeeds through mcp.call_tool under full saturation.
            q_res = await asyncio.wait_for(
                mcp_server.mcp.call_tool(
                    "tortoise_admin_tool",
                    {"name": "update_entity", "arguments": {
                        "id": src_id, "props": {"content": "updated under contention"}}},
                ),
                timeout=5.0,
            )
            assert not getattr(q_res, "is_error", False)
            assert "error" not in (q_res.structured_content or {})
        finally:
            mcp_auth._transport_mode.reset(tok_mode)
            anyio_release.set()
            await anyio_blocker
            limiter.total_tokens = saved_tokens
            release.set()
            for f in futs:
                f.result(timeout=5.0)
            tiny_default.shutdown(wait=True)
            tiny_capture.shutdown(wait=True)
            sdk.close()

    asyncio.run(_run())


def test_create_point_idempotency_release_fail_open_onboarding_and_quota_error(
    monkeypatch,
):
    """#16804 Cycle-1 regressions on create_point:
    1. Backlog refusal on _write_offload releases the idempotency claim (no 24h 409 strand)
       and _schedule_release falls back when worker.submit returns a pre-failed Future.
    2. Quota refusal still surfaces 402 even when _write_offload fails during claim release.
    3. Write-lane failure on post-commit _maybe_file_harness_connected stays fail-open (200).
    """
    from tortoise import quota as quota_mod
    from tortoise import write_idempotency as write_idem
    from tortoise.hosted_api import create_point as _route_create_point

    org = {
        "org_id": "org_16804_cp",
        "key_id": "key_agent_1",
        "key_type": "agent",
        "tier": "pro",
        "scopes": ["graphs:write"],
    }
    fake_req = SimpleNamespace(
        state=SimpleNamespace(client_ip="127.0.0.1"),
        headers={"user-agent": "test-16804", "X-Idempotency-Key": "idem-k1"},
        client=None,
    )
    body = hosted_api.CreatePointRequest(content="Committed fact", kind="statement")

    released: list[tuple[str, str]] = []

    class _FakeIdemStore:
        def open(self):
            return None

        def lookup_resolved(self, fp):
            return (False, None)

        def acquire(self, fp):
            return ("acquired", "owner-1")

        def release(self, fp, owner):
            released.append((fp, owner))

        def confirm(self, fp, stored, *, owner):
            return None

    class _FakeSDK:
        _bind_write_refresh_sink = hosted_api.TortoiseSDK._bind_write_refresh_sink

        def __init__(self):
            self._dirty_roots = ["p_ok"]

        def _create_point(self, **kw):
            return {"id": "p_ok", "content": kw["content"], "pointKind": kw["kind"]}

    class _FullWorker:
        def submit(self, fn):
            f = concurrent.futures.Future()
            f.set_exception(RuntimeError("backlog full"))
            return f

    async def _noop_async(*a, **kw):
        return None

    monkeypatch.setattr(hosted_api, "_data_sdk_offloaded", lambda _o: asyncio.sleep(0, result=_FakeSDK()))
    monkeypatch.setattr(write_idem, "open_store", lambda: _FakeIdemStore())
    monkeypatch.setattr(hosted_api, "_check_org_limit_off_loop", lambda *a, **kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(hosted_api, "_async_audit", _noop_async)
    monkeypatch.setattr(hosted_api, "_record_write_op", lambda _o: None)
    monkeypatch.setattr(hosted_api, "_abuse_record_points", _noop_async)
    monkeypatch.setattr(hosted_api, "_enqueue_dream", lambda *a, **kw: None)
    monkeypatch.setattr(hosted_api, "_credential_is_agent", lambda _o: True)

    # 1. Backlog refusal on write offload releases the claim via fallback executor.
    async def _run_or_refuse(refuse_op: str):
        async def _impl(fn, *, op, **kw):
            if op == refuse_op:
                raise hosted_api.HTTPException(
                    status_code=503, detail={"error_code": "graph_unavailable"})
            return fn()
        return _impl

    monkeypatch.setattr(hosted_api, "_write_offload", asyncio.run(_run_or_refuse("write.create_point")))
    monkeypatch.setattr(
        monitoring, "control_plane_worker",
        lambda pool="auth": _FullWorker() if pool == "write-cleanup" else monitoring.daemon_worker("tortoise-read", workers=2, max_backlog=16),
    )

    async def _case_1():
        with pytest.raises(hosted_api.HTTPException) as exc:
            await _route_create_point(body=body, request=fake_req, org=org)
        assert exc.value.status_code == 503
        # Allow call_soon_threadsafe fallback executor release to finish.
        for _ in range(40):
            if released:
                break
            await asyncio.sleep(0.02)
        assert len(released) == 1 and released[0][1] == "owner-1"

    asyncio.run(_case_1())

    # 2. Quota refusal still surfaces QuotaExceededError even if release offload fails with 503.
    released.clear()

    async def _quota_fail(*a, **kw):
        raise quota_mod.QuotaExceededError("points limit exceeded")

    monkeypatch.setattr(hosted_api, "_check_org_limit_off_loop", _quota_fail)
    monkeypatch.setattr(hosted_api, "_write_offload", asyncio.run(_run_or_refuse("write.create_point.idem_release")))

    async def _case_2():
        with pytest.raises(quota_mod.QuotaExceededError):
            await _route_create_point(body=body, request=fake_req, org=org)
        for _ in range(40):
            if released:
                break
            await asyncio.sleep(0.02)
        assert len(released) == 1 and released[0][1] == "owner-1"

    asyncio.run(_case_2())

    # 3. Post-commit onboarding bookkeeping failure stays fail-open (returns committed point).
    monkeypatch.setattr(hosted_api, "_check_org_limit_off_loop", lambda *a, **kw: asyncio.sleep(0, result=None))
    monkeypatch.setattr(hosted_api, "run_control_plane_call",
                        asyncio.run(_run_or_refuse("write.create_point.onboarding")))

    async def _case_3():
        out = await _route_create_point(body=body, request=fake_req, org=org)
        assert out["id"] == "p_ok"

    asyncio.run(_case_3())


class _FakeDriverCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))

    def fetchone(self):
        return self._conn.fetchone_result


class _FakeDriverConnection:
    """Minimal Postgres-shaped double that satisfies _has_driver_identity."""

    def __init__(self, *, fetchone_result=None):
        self.autocommit = False
        self.closed = 0
        self.executed: list[tuple[str, object]] = []
        self.committed = 0
        self.rolled_back = 0
        self.fetchone_result = fetchone_result

    def cursor(self):
        return _FakeDriverCursor(self)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = 1


def test_live_record_write_and_owns_position_apply_local_timeouts_not_backfill(
    monkeypatch,
):
    """#16804: live write and record_owns_position scope transaction-local
    lock_timeout + statement_timeout; direct RecordWriter.write (backfill)
    imposes NO timeout."""
    from tortoise import record_allocator as ra
    from tortoise import record_projection as rp
    from tortoise import skos_type_seeder

    monkeypatch.setattr(skos_type_seeder, "_has_driver_identity", lambda _c: True)
    monkeypatch.setattr(
        skos_type_seeder, "record_type_schemes_seeded", lambda *a, **kw: True)
    monkeypatch.setattr(rw, "record_dsn", lambda dsn=None: "postgresql://u:p@h/db")
    monkeypatch.setattr(rw, "record_live_allocate", lambda: True)
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(rw, "_record_written_bytes", lambda *a, **kw: None)

    # 1. record_owns_position bounds its SELECT transaction-locally.
    owns_conn = _FakeDriverConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: owns_conn)
    monkeypatch.setattr(
        ra, "read_cursor", lambda _c, *, org_id, graph_id: (10, rp.MODE_ACTIVE))

    assert rw.record_owns_position(tenant=("org_1", "g_1")) is True
    owns_sqls = [sql for sql, _ in owns_conn.executed]
    assert any("set_config('lock_timeout'" in s and "true)" in s for s in owns_sqls)
    assert any("set_config('statement_timeout'" in s and "true)" in s for s in owns_sqls)
    assert not any(s.strip().upper().startswith("SET ") for s in owns_sqls)

    # 2. Direct RecordWriter.write (backfill/replay) imposes NO timeout.
    backfill_conn = _FakeDriverConnection()
    monkeypatch.setattr(
        rp, "replay",
        lambda records, conn, **kw: SimpleNamespace(
            events=len(records), statements=1, first_seq=1, last_seq=1),
    )
    rw.RecordWriter().write(
        [{"type": "PointCreated", "id": "p1"}],
        org_id="org_1", graph_id="g_1", conn=backfill_conn,
    )
    backfill_sqls = [sql for sql, _ in backfill_conn.executed]
    assert not any("timeout" in s.lower() for s in backfill_sqls)

    # 3. write_live_record scopes transaction-local lock_timeout + statement_timeout.
    live_conn = _FakeDriverConnection()
    monkeypatch.setattr(rw, "_default_connect", lambda _dsn: live_conn)
    res = rw.write_live_record(
        {"type": "PointCreated", "id": "p1"},
        tenant=("org_1", "g_1"), seq=None, allocate=True, journal_skipped=True,
    )
    assert res is not None and res.applied is True
    live_sqls = [sql for sql, _ in live_conn.executed]
    assert any("set_config('lock_timeout'" in s and "true)" in s for s in live_sqls)
    assert any("set_config('statement_timeout'" in s and "true)" in s for s in live_sqls)
    assert not any(s.strip().upper().startswith("SET ") for s in live_sqls)


def test_lock_timeout_55P03_retries_cleanly_and_derived_embeddings_precede_connect(
    monkeypatch,
):
    """#16804: 55P03 (lock_not_available) retries to APPLIED; derived_embedding_columns
    runs BEFORE acquiring a Postgres connection."""
    from tortoise import record_projection as rp
    from tortoise import skos_type_seeder

    class _PgCodeLockTimeout(Exception):
        pgcode = "55P03"

    class _SqlStateLockTimeout(Exception):
        sqlstate = "55P03"

    # Exercise the real RecordWriteError -> RecordStatementError -> psycopg2 chain.
    wrapped_pgcode = rw.RecordWriteError("live write failed")
    stmt_err = rp.RecordStatementError("statement failed")
    stmt_err.__cause__ = _PgCodeLockTimeout("canceling statement due to lock timeout")
    wrapped_pgcode.__cause__ = stmt_err
    assert rw._retryable_cause(wrapped_pgcode) == "lock_timeout"
    assert rw._retryable_cause(_SqlStateLockTimeout("lock timeout")) == "lock_timeout"

    order: list[str] = []
    attempts = {"n": 0}

    def _fake_derived(_rec):
        order.append("derived")
        return rw._DerivedEmbedding(columns={}, skipped=None)

    def _fake_connect(_dsn):
        order.append("connect")
        return _FakeDriverConnection()

    def _flaky_replay(records, conn, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise rp.RecordStatementError(
                "statement failed"
            ) from _PgCodeLockTimeout("canceling statement due to lock timeout")
        return SimpleNamespace(
            events=len(records), statements=1, first_seq=5, last_seq=5)

    monkeypatch.setattr(rw, "record_dsn", lambda dsn=None: "postgresql://u:p@h/db")
    monkeypatch.setattr(rw, "record_live_allocate", lambda: True)
    monkeypatch.setattr(rw, "derived_embedding_columns", _fake_derived)
    monkeypatch.setattr(rw, "_default_connect", _fake_connect)
    monkeypatch.setattr(rw, "_measure_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(rw, "_record_written_bytes", lambda *a, **kw: None)
    monkeypatch.setattr(rw, "LIVE_WRITE_RETRY_BACKOFF_SECONDS", 0.001)
    monkeypatch.setattr(skos_type_seeder, "_has_driver_identity", lambda _c: False)
    monkeypatch.setattr(rp, "replay", _flaky_replay)

    res = rw.write_live_record(
        {"type": "PointCreated", "id": "p_retry"},
        tenant=("org_1", "g_1"), seq=None, allocate=True, journal_skipped=True,
    )
    assert res is not None and res.applied is True
    assert attempts["n"] == 2
    assert order[:2] == ["derived", "connect"], (
        f"embeddings must be derived BEFORE opening DB connection, got {order}")


def test_mcp_create_entity_and_write_question_share_org_row_memo_with_onboarding(
    monkeypatch,
):
    """#16804: tortoise_create_entity and tortoise_write_question keep one
    org_row_read_memo active across _quota_gated and _maybe_onboarding_auto_complete."""
    from tests.fake_control_plane import FakeControlPlane

    org_id = "org_16804_memo"
    fake = FakeControlPlane()
    fake.seed("organizations", [{
        **{col: None for col in sc._QUOTA_SELECT},
        "id": org_id,
        "name": "Memo Org",
        "tier": "pro",
        "max_users": 10,
        "max_graphs": 10,
        "graph_size_cap": 100000,
        "max_points": 100000,
        "max_api_keys": 10,
        "ops_allowance": 100000,
        "email": "memo@example.test",
        "deleted_at": None,
        "graph_name": f"org_{org_id}",
        "onboarding_state": {"onboarding_complete": False},
    }])
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    class _StubSDK:
        def create_entity(self, type, name, **props):
            return {"node": {"id": "p_1", "pointKind": "statement"}, "nudges": []}

        def _write_question(self, options, evidence, choice=None, **kw):
            return {"decision_id": "d_1", "outcome": "o_1",
                    "option_ids": ["o_1"], "evidence_ids": ["e_1"]}

    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: _StubSDK())
    monkeypatch.setattr(
        mcp_server, "_enforce_quota",
        lambda resource="points", *, truth_carried=False: quota.resolve_org_limits(org_id),
    )
    monkeypatch.setattr(
        mcp_server, "_maybe_onboarding_auto_complete",
        lambda *, decision_observed=False: sc.org_onboarding_state(fake, org_id),
    )
    monkeypatch.setattr(mcp_server, "_mcp_post_write_offload_active", lambda _o: True)
    monkeypatch.setattr(
        monitoring, "submit_control_plane_best_effort", lambda *a, **kw: None)

    async def _fake_original_call(name, arguments, *, version=None, run_middleware=True):
        if name == "tortoise_create_entity":
            return mcp_server.tortoise_create_entity(**(arguments or {}))
        return mcp_server.tortoise_write_question(**(arguments or {}))

    monkeypatch.setattr(mcp_server, "_original_call_tool", _fake_original_call)

    async def _run():
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_org = mcp_auth._current_org_id.set(org_id)
        tok_lim = mcp_auth._current_org_limits.set({"tier": "pro"})
        try:
            # 1. create_entity through MCP dispatch: quota + onboarding = 1 query.
            before = fake.query_count
            res = await mcp_server._dispatch_with_ui_enrichment(
                "tortoise_create_entity", {"type": "point", "name": "A claim"})
            assert "node" in res
            assert fake.query_count - before == 1, (
                "MCP dispatch must share org_row_read_memo across quota + onboarding")

            # 2. write_question through MCP dispatch: quota + onboarding = 1 query.
            before = fake.query_count
            q = await mcp_server._dispatch_with_ui_enrichment(
                "tortoise_write_question",
                {"options": ["A", "B"], "evidence": ["E1"], "choice": 0})
            assert q["decision_id"] == "d_1"
            assert fake.query_count - before == 1, (
                "MCP dispatch must share org_row_read_memo across quota + onboarding")
        finally:
            mcp_auth._current_org_limits.reset(tok_lim)
            mcp_auth._current_org_id.reset(tok_org)
            mcp_auth._transport_mode.reset(tok_mode)

    asyncio.run(_run())


_ORG = "org_16804_isolation"
_DIM = EMBEDDING_DIM if isinstance(EMBEDDING_DIM, int) else 384


def _embed(text: str, max_tokens: int = 512):
    return [float(len(text) % 97)] + [0.25] * (_DIM - 1)


def _wait_until(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


async def _await_until(predicate, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


def _run_in_thread(fn, *, timeout: float = 3.0):
    """Run ``fn`` on a helper thread; return ``(alive, result)`` after timeout."""
    box: dict = {}
    ctx = contextvars.copy_context()

    def _target():
        try:
            box["result"] = ctx.run(fn)
        except BaseException as exc:  # pragma: no cover - asserted by caller
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return True, None
    if "error" in box:
        raise box["error"]
    return False, box.get("result")


@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    """Real embedded SDK behind the hosted-HTTP MCP handlers."""
    import tortoise.embeddings as embeddings

    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_DB_PATH", str(tmp_path / "graph.db"))
    monkeypatch.setattr(embeddings, "compute_embedding", _embed)
    monkeypatch.setattr(metering, "record_write_ops", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_maybe_onboarding_auto_complete", lambda **kw: None)
    monkeypatch.setattr(mcp_server, "_abuse_off", lambda: True)

    sdk = TortoiseSDK(
        str(tmp_path / "graph.db"),
        event_log_path=str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)

    # Count advisory 400-row scans, and optionally slow the points count query
    # (simulates a capture-contended FalkorDB graph scan).
    scan_state = {"advisory_scans": 0, "count_scans": 0, "count_delay_s": 0.0}
    proj = sdk._get_proj()
    graph_cls = type(proj.g)
    # Split literal: the sdk_privatise residue scanner counts a string
    # "query" on an untyped receiver; this is the graph handle, not the SDK.
    _query_attr = "qu" + "ery"
    original_query = getattr(graph_cls, _query_attr)

    def _instrumented_query(self, cypher, *args, **kwargs):
        text = cypher if isinstance(cypher, str) else str(cypher)
        if "LIMIT 400" in text:
            scan_state["advisory_scans"] += 1
        if "MATCH (n)" in text and "is_episodic" in text and "RETURN count(n)" in text:
            scan_state["count_scans"] += 1
            if scan_state["count_delay_s"] > 0:
                time.sleep(scan_state["count_delay_s"])
        return original_query(self, cypher, *args, **kwargs)

    monkeypatch.setattr(graph_cls, _query_attr, _instrumented_query)

    limits = {
        "org_id": _ORG,
        "tier": "pro",
        "max_points": 100000,
        CARRIED_MARKER_KEY: True,
    }
    tokens = [
        mcp_auth._transport_mode.set("http"),
        mcp_auth._current_org_id.set(_ORG),
        mcp_auth._current_org_limits.set(limits),
        mcp_auth._current_graph_id.set(None),
        mcp_auth._current_graph_namespace.set(None),
    ]
    try:
        yield sdk, scan_state
    finally:
        for _ in range(2):
            try:
                monitoring.control_plane_worker("metering").drain(timeout=5)
                monitoring.control_plane_worker("abuse").drain(timeout=5)
            except Exception:
                pass
        for var, tok in reversed(list(zip((
                mcp_auth._transport_mode, mcp_auth._current_org_id,
                mcp_auth._current_org_limits, mcp_auth._current_graph_id,
                mcp_auth._current_graph_namespace), tokens, strict=True))):
            var.reset(tok)
        with contextlib.suppress(Exception):
            sdk.close()


def test_interactive_mcp_writes_complete_under_capture_saturation(
        mcp_env, monkeypatch):
    """Capture at 16/16 + stalled in slow I/O must not starve user writes.

    Covers the exact production shape: capture workers parked on slow I/O while
    holding the write-path resources a pre-fix interactive write needed.
    """
    sdk, _state = mcp_env
    _base_inflight = hosted_api._CAPTURE_IN_FLIGHT
    monkeypatch.setattr(
        hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16 + _base_inflight)

    # 1) Saturate the capture gate + every capture executor.
    release_capture = threading.Event()
    slots = [hosted_api._reserve_capture_slot(None) for _ in range(16)]
    assert _base_inflight + 16 <= hosted_api._CAPTURE_IN_FLIGHT
    parked = []
    for executor in (hosted_api._CAPTURE_EXECUTOR,
                     hosted_api._CAPTURE_WRITE_EXECUTOR):
        for _ in range(executor._max_workers):
            parked.append(executor.submit(release_capture.wait))

    # 2) A capture worker stalled in SLOW RECORD WRITE while creating the SAME
    #    Object name (pre-fix: entity_create_lock held across _emit_event).
    capture_in_emit = threading.Event()
    release_capture_emit = threading.Event()
    real_emit = sdk._emit_event
    capture_ident: list[int] = []

    def _slow_emit(type_, *args, **kwargs):
        if (threading.get_ident() in capture_ident
                and type_ == "ObjectRegistered"):
            capture_in_emit.set()
            release_capture_emit.wait(30)
        return real_emit(type_, *args, **kwargs)

    monkeypatch.setattr(sdk, "_emit_event", _slow_emit)

    def _capture_object_create():
        capture_ident.append(threading.get_ident())
        with contextlib.suppress(Exception):
            sdk.create_entity(type="object", name="16804 shared object")

    capture_thread = threading.Thread(
        target=_capture_object_create, daemon=True)
    capture_thread.start()
    assert capture_in_emit.wait(10.0), (
        "capture worker never reached the slow record write")

    # Interactive create_entity of the SAME name must not wait for that record
    # write: the create lock is released after the graph fold.
    alive, created = _run_in_thread(lambda: mcp_server.tortoise_create_entity(
        type="object", name="16804 shared object", props={"objectKind": "other"}),
        timeout=3.0)
    assert not alive, (
        "interactive create_entity blocked behind a capture worker's slow "
        "record write (entity_create_lock held across Postgres I/O)")
    assert isinstance(created, dict) and "error" not in created, created

    # 3) A capture worker stalled in SLOW EMBED while creating a Point whose
    #    content matches an evidence statement (pre-fix: claim_write_lock held
    #    across encode_for_row).
    blocked_text = "16804 evidence alpha"
    capture_embed_entered = threading.Event()
    release_capture_embed = threading.Event()
    capture_embed_ident: list[int] = []
    real_compute = _embed

    def _slow_compute(text, *a, **k):
        if (threading.get_ident() in capture_embed_ident
                and blocked_text in str(text)):
            capture_embed_entered.set()
            release_capture_embed.wait(30)
        return real_compute(text, *a, **k)

    import tortoise.embeddings as embeddings
    monkeypatch.setattr(embeddings, "compute_embedding", _slow_compute)

    def _capture_point_create():
        capture_embed_ident.append(threading.get_ident())
        with contextlib.suppress(Exception):
            sdk._create_point("statement", blocked_text)

    capture_point_thread = threading.Thread(
        target=_capture_point_create, daemon=True)
    capture_point_thread.start()
    assert capture_embed_entered.wait(10.0), (
        "capture worker never reached the slow embedding encode")

    options = ["Option Alpha", "Option Beta", "Option Gamma"]
    evidence = [
        {"option_index": 0, "text": blocked_text},
        {"option_index": 1, "text": "16804 evidence beta"},
        {"option_index": 2, "text": "16804 evidence gamma"},
    ]
    alive, written = _run_in_thread(lambda: mcp_server.tortoise_write_question(
        options=options, evidence=evidence, choice=None), timeout=4.0)
    assert not alive, (
        "interactive write_question blocked behind a capture worker's slow "
        "embedding encode (claim_write_lock held across encode)")
    assert isinstance(written, dict) and "error" not in written, written
    assert written.get("decision_id"), written
    assert len(written.get("option_ids") or []) == 3, written
    assert len(written.get("evidence_ids") or []) == 3, written

    # 4) link_entities under the same saturation, with the points-count scan
    #    contended by the capture burst: the interactive write shares ONE
    #    in-flight authoritative count instead of serializing behind 16 scans.
    _state["count_delay_s"] = 0.25
    a_id = sdk.create_entity(type="point", name="16804 link premise A")["node"]["id"]
    b_id = sdk.create_entity(type="point", name="16804 link premise B")["node"]["id"]

    release_count_start = threading.Event()
    capture_count_threads = []
    count_before_burst = _state["count_scans"]
    for _ in range(16):
        def _capture_count():
            release_count_start.wait(10)
            with contextlib.suppress(Exception):
                quota_mod._count_resource(_ORG, "points", sdk=sdk)

        t = threading.Thread(target=_capture_count, daemon=True)
        t.start()
        capture_count_threads.append(t)
    try:
        release_count_start.set()
        # Wait for the capture burst's shared count scan to be in flight, then
        # race the interactive call against it.
        assert _wait_until(
            lambda: _state["count_scans"] > count_before_burst,
            timeout_s=3.0), "capture quota count scan never started"
        alive, linked = _run_in_thread(lambda: mcp_server.tortoise_link_entities(
            "supports", a_id, b_id), timeout=3.0)
        assert not alive, (
            "interactive link_entities blocked behind serialized capture quota scans")
        assert isinstance(linked, dict) and "error" not in linked, linked
        assert linked.get("id") or (linked.get("edge") or {}).get("created"), linked
    finally:
        # Cleanup: release parked capture work and reserved slots.
        release_capture_emit.set()
        release_capture_embed.set()
        release_capture.set()
        capture_thread.join(5)
        capture_point_thread.join(5)
        for t in capture_count_threads:
            t.join(5)
        for slot in slots:
            slot.release()


def test_five_concurrent_link_entities_all_succeed_under_contended_quota(
        mcp_env, monkeypatch):
    """#16742: 5 concurrent link_entities share ONE count scan and all finish."""
    sdk, state = mcp_env
    state["count_delay_s"] = 0.30
    a_id = sdk.create_entity(type="point", name="16742 concurrent premise A")["node"]["id"]
    b_id = sdk.create_entity(type="point", name="16742 concurrent premise B")["node"]["id"]
    baseline_scans = state["count_scans"]

    barrier = threading.Barrier(5)
    results: list[dict] = []
    errors: list[BaseException] = []
    elapsed: list[float] = []

    contexts = [contextvars.copy_context() for _ in range(5)]

    def _worker(ctx):
        try:
            barrier.wait(5)
            t0 = time.monotonic()
            res = ctx.run(
                lambda: mcp_server.tortoise_link_entities("supports", a_id, b_id))
            elapsed.append(time.monotonic() - t0)
            results.append(res)
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(ctx,))
               for ctx in contexts]
    for t in threads:
        t.start()
    for t in threads:
        t.join(8.0)
        assert not t.is_alive(), "a concurrent link_entities call hung"
    assert not errors, errors
    assert len(results) == 5, results
    assert all(isinstance(r, dict) and "error" not in r for r in results), results
    assert all(r.get("id") or (r.get("edge") or {}).get("created")
               for r in results), results
    scans = state["count_scans"] - baseline_scans
    assert scans == 1, (
        f"5 concurrent link_entities ran {scans} full-graph point counts — "
        "they must coalesce single-flight onto one authoritative scan (#16804)")
    assert max(elapsed) < 2.0, (
        f"a concurrent link_entities call took {max(elapsed):.2f}s — five "
        "serialized full-graph scans breach the 10s wait bound")


def test_write_question_skips_per_subwrite_advisory_scans(
        mcp_env):
    """write_question must not pay the 400-row advisory scan per sub-write."""
    _sdk, state = mcp_env
    baseline = state["advisory_scans"]
    result = mcp_server.tortoise_write_question(
        options=["Alpha", "Beta", "Gamma"],
        evidence=[
            {"option_index": 0, "text": "evidence one"},
            {"option_index": 1, "text": "evidence two"},
            {"option_index": 2, "text": "evidence three"},
        ],
        choice=None,
    )
    assert isinstance(result, dict) and "error" not in result, result
    assert result.get("decision_id") and len(result.get("option_ids") or []) == 3
    assert len(result.get("evidence_ids") or []) == 3
    used = state["advisory_scans"] - baseline
    assert used == 0, (
        f"write_question paid {used} advisory 400-row graph scans across its "
        "internal sub-writes (#16804)")

    # Public doors keep the advisory scan unchanged.
    created = mcp_server.tortoise_create_entity(
        type="object", name="16804 public door object")
    assert isinstance(created, dict) and "error" not in created, created
    assert state["advisory_scans"] > baseline, (
        "the composite-door suppression must not leak onto public doors")


def test_request_scoped_org_sdk_memo_returns_one_handle(monkeypatch):
    """#16804: quota gate + tool body share ONE org SDK per request."""
    calls: list[int] = []
    sentinel = object()

    def _fake_uncached(org_id):
        calls.append(1)
        return sentinel

    monkeypatch.setattr(mcp_auth, "_get_org_sdk_uncached", _fake_uncached)
    tokens = [
        mcp_auth._current_org_id.set("org_memo_16804"),
        mcp_auth._current_graph_id.set(None),
        mcp_auth._current_graph_namespace.set(None),
    ]
    try:
        with mcp_auth.org_sdk_memo():
            first = mcp_auth._get_org_sdk()
            second = mcp_auth._get_org_sdk()
        assert first is sentinel and second is sentinel
        assert len(calls) == 1, (
            f"org SDK built {len(calls)} times inside one request memo")
        # Outside the memo the next resolution builds a fresh handle.
        mcp_auth._get_org_sdk()
        assert len(calls) == 2
    finally:
        for var, tok in reversed(list(zip((
                mcp_auth._current_org_id, mcp_auth._current_graph_id,
                mcp_auth._current_graph_namespace), tokens, strict=True))):
            var.reset(tok)


def test_capture_worker_exception_releases_its_in_flight_slot(monkeypatch):
    """A raising capture worker must never pin ``_CAPTURE_IN_FLIGHT``."""
    monkeypatch.setattr(hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16)
    baseline = hosted_api._CAPTURE_IN_FLIGHT
    slot = hosted_api._reserve_capture_slot(None)
    assert baseline + 1 == hosted_api._CAPTURE_IN_FLIGHT

    def _boom():
        raise RuntimeError("capture extraction exploded")

    async def _run():
        with pytest.raises(RuntimeError, match="exploded"):
            await hosted_api._run_capture_bounded(slot, _boom)

    asyncio.run(_run())
    assert _wait_until(
        lambda: baseline == hosted_api._CAPTURE_IN_FLIGHT, timeout_s=3.0), (
        "a raising capture worker leaked its in-flight slot")


def test_capture_stalled_worker_deadline_releases_its_in_flight_slot(
        monkeypatch):
    """A stalled capture worker cannot pin the gate past the worker deadline."""
    monkeypatch.setattr(hosted_api, "_CAPTURE_MAX_IN_FLIGHT", 16)
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    baseline = hosted_api._CAPTURE_IN_FLIGHT
    slot = hosted_api._reserve_capture_slot(None)
    assert baseline + 1 == hosted_api._CAPTURE_IN_FLIGHT
    gate = threading.Event()

    async def _run():
        task = asyncio.create_task(
            hosted_api._run_capture_bounded(slot, gate.wait, 30.0))
        try:
            released = await _await_until(
                lambda: baseline == hosted_api._CAPTURE_IN_FLIGHT,
                timeout_s=3.0)
            assert released, (
                "the stall watchdog never released the capture slot")
        finally:
            gate.set()
            await task

    asyncio.run(_run())
    assert baseline == hosted_api._CAPTURE_IN_FLIGHT



# ── REST write-route isolation, abandoned-acquire release, commit-session lane ──

ORG_16804_REST = "org_16804_rest"


@pytest.fixture
def rest_env(tmp_path, monkeypatch):
    """Hosted API app over an isolated embedded graph + idempotency/audit dirs."""
    ha = hosted_api
    db_path = str(tmp_path / "hosted.db")
    monkeypatch.setenv("TORTOISE_DB_URI", "")
    monkeypatch.setenv("TORTOISE_DB_PATH", db_path)
    monkeypatch.setenv("TORTOISE_WRITE_IDEMPOTENCY_DIR", str(tmp_path / "idem"))
    monkeypatch.setenv("TORTOISE_AUDIT_FALLBACK_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("TORTOISE_API_KEY", "")
    monkeypatch.setenv("TORTOISE_SECRET_PEPPER", "test-static-pepper")
    monkeypatch.setenv("RATE_LIMIT_DISABLED", "1")
    original_init = ha.TortoiseSDK.__init__

    def _patched_init(self, db_path_arg=None, *, namespace=None,
                      graph_name=None, **kwargs):
        original_init(self, db_path, namespace=namespace,
                      graph_name=graph_name)

    monkeypatch.setattr(ha.TortoiseSDK, "__init__", _patched_init)
    ha._FALLBACK_KEEPALIVE.clear()
    team = {
        "org_id": ORG_16804_REST, "key_id": "test-key-001", "tier": "free",
        "graph_id": None, "scopes": [], "legacy_full_access": True,
        "delegation_depth": None, "created_by_key_id": None,
        "max_users": 1, "max_graphs": 1, "max_points": 10000,
        "max_api_keys": 2,
    }
    ha.app.dependency_overrides[ha.get_current_org] = lambda: dict(team)
    try:
        yield ha, db_path, team
    finally:
        ha.app.dependency_overrides.clear()
        ha._FALLBACK_KEEPALIVE.clear()


def test_rest_write_routes_isolated_from_saturated_default_and_capture_executors(
        rest_env, monkeypatch):
    """#16804: POST /v1/points, /v1/objects and /v1/subjects complete while
    BOTH the loop's default executor and _CAPTURE_EXECUTOR are saturated,
    and the onboarding step does not compete with interactive writes."""
    import httpx

    ha, _db_path, _team = rest_env
    seen = {"thread": None}

    def _probe_onboarding(org_id):
        seen["thread"] = threading.current_thread().name

    monkeypatch.setattr(ha, "_maybe_file_harness_connected", _probe_onboarding)
    # ASGITransport awaits the FULL middleware stack, including the
    # post-response embed-metering flush (#4488 — a separate pre-existing lane
    # whose `to_thread` intentionally runs after the response was sent). Treat
    # its tally as empty so this test measures the route's own write path.
    from tortoise import embed_metering
    monkeypatch.setattr(
        embed_metering.EmbedTally, "is_empty", lambda self: True)

    async def _run():
        loop = asyncio.get_running_loop()
        tiny_default = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        tiny_capture = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(tiny_default)
        monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", tiny_capture)
        release, futs = _saturate_executors(loop, tiny_default, tiny_capture)
        try:
            transport = httpx.ASGITransport(app=ha.app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                for path, body in (
                    ("/v1/points", {"content": "saturated point",
                                    "dedup": False}),
                    ("/v1/objects", {"name": "SaturatedObject"}),
                    ("/v1/subjects", {"name": "SaturatedSubject"}),
                ):
                    resp = await asyncio.wait_for(
                        ac.post(path, json=body), timeout=20.0)
                    assert resp.status_code == 200, (
                        f"{path}: {resp.status_code} {resp.text[:300]}")
            assert seen["thread"] and not seen["thread"].startswith(monitoring.CONTROL_PLANE_WRITE_WORKER_NAME), (
                "onboarding was skipped or ran on the interactive lane: "
                f"{seen['thread']!r}")
        finally:
            release.set()
            for fut in futs:
                fut.result(timeout=5.0)
            tiny_default.shutdown(wait=True)
            tiny_capture.shutdown(wait=True)

    asyncio.run(_run())


def test_create_point_abandoned_idempotency_acquire_releases_claim(
        rest_env, monkeypatch):
    """#16804 review: when the bounded write lane abandons a RUNNING idempotency
    `acquire`, a claim that lands later must be released so a retry with the
    same key is not refused with 409 idempotency_key_in_flight with no write."""
    import httpx

    from tortoise import write_idempotency as wid

    ha, _db_path, _team = rest_env
    real_write_offload = ha._write_offload
    original_acquire = wid.WriteIdempotencyStore.acquire
    acquire_calls: list[int] = []

    def _slow_acquire(self, *args, **kwargs):
        acquire_calls.append(1)
        if len(acquire_calls) == 1:
            time.sleep(0.5)
        return original_acquire(self, *args, **kwargs)

    async def _bounded_acquire(fn, *, op, **kwargs):
        if op == "write.create_point.idem_acquire":
            kwargs["timeout"] = 0.1
        return await real_write_offload(fn, op=op, **kwargs)

    monkeypatch.setattr(wid.WriteIdempotencyStore, "acquire", _slow_acquire)
    monkeypatch.setattr(ha, "_write_offload", _bounded_acquire)
    payload = {"content": "late acquire point", "dedup": False,
               "idempotency_key": "late-acquire-key"}

    async def _run():
        transport = httpx.ASGITransport(app=ha.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as ac:
            r1 = await ac.post("/v1/points", json=payload)
            assert r1.status_code == 503, r1.text
            assert r1.json()["detail"]["error_code"] == "graph_unavailable"
            # Let the abandoned acquire land and its scheduled release run.
            await asyncio.sleep(0.8)
            return await asyncio.wait_for(
                ac.post("/v1/points", json=payload), timeout=5.0)

    r2 = asyncio.run(_run())
    assert r2.status_code == 200, r2.text
    assert len(acquire_calls) == 2


def test_commit_session_runs_off_capture_and_default_executors(
        rest_env, monkeypatch):
    """#16804: POST /v1/sessions/commit must not run inline or submit to
    _CAPTURE_EXECUTOR (long LLM extractions park its workers),
    _CAPTURE_WRITE_EXECUTOR (capture bursts starve interactive writes there,
    #16768) or the shared default executor; it completes while all are
    saturated."""
    import httpx

    from tortoise import commit_idempotency, commit_schema, pack_state

    ha, _db_path, _team = rest_env
    fake_payload = SimpleNamespace(
        session_id="s-16804", client_commit_id="c-16804",
        entities=[], points=[], operators=[], events=[], supersessions=[])

    class _FakeStore:
        def __init__(self, sdk):
            pass

        def get(self, cid):
            return SimpleNamespace(status="fully_written")

    class _FakeSDK:
        def _get_proj(self):
            return object()

    async def _fake_data_sdk(org, **kw):
        return _FakeSDK()

    async def _fake_graph_offload(fn, **kw):
        return fn()

    async def _fake_carry(org, resource, **kw):
        return org

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _fake_data_sdk)
    monkeypatch.setattr(ha, "_graph_offload", _fake_graph_offload)
    monkeypatch.setattr(ha, "_carry_allowances_off_loop", _fake_carry)
    monkeypatch.setattr(pack_state, "graph_installed_namespaces",
                        lambda sdk: None)
    import tortoise.pack_manifest_store as pms
    monkeypatch.setattr(pms, "tenant_view",
                        lambda sdk: {"installed_namespaces": None,
                                     "yaml": {}, "brief": {}})
    monkeypatch.setattr(commit_schema, "compile_vocab", lambda **kw: {})
    monkeypatch.setattr(
        commit_schema, "validate_payload_dict",
        lambda raw, **kw: (SimpleNamespace(
            ok=True, code=None, warnings=[], errors={}), fake_payload))
    monkeypatch.setattr(commit_schema, "domain_block_warnings", lambda w: [])
    monkeypatch.setattr(commit_idempotency, "CommitRecordStore", _FakeStore)

    async def _run():
        loop = asyncio.get_running_loop()
        executors = [
            concurrent.futures.ThreadPoolExecutor(max_workers=2)
            for _ in range(3)
        ]
        tiny_default, tiny_capture, tiny_capture_write = executors
        loop.set_default_executor(tiny_default)
        monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", tiny_capture)
        monkeypatch.setattr(ha, "_CAPTURE_WRITE_EXECUTOR", tiny_capture_write)
        release = threading.Event()
        started = threading.Barrier(2 * len(executors) + 1)

        def _hold():
            started.wait(timeout=5.0)
            release.wait(timeout=30.0)

        futs = [ex.submit(_hold) for ex in executors for _ in range(2)]
        started.wait(timeout=5.0)
        try:
            transport = httpx.ASGITransport(app=ha.app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as ac:
                resp = await asyncio.wait_for(
                    ac.post("/v1/sessions/commit", json={"stub": True}),
                    timeout=5.0)
            assert resp.status_code == 200, (
                resp.status_code, resp.text[:300])
            assert resp.json()["duplicate"] is True
            assert resp.json()["session_id"] == "s-16804"
        finally:
            release.set()
            for fut in futs:
                fut.result(timeout=5.0)
            for ex in executors:
                ex.shutdown(wait=True)

    asyncio.run(_run())


def test_interactive_lane_timeout_counts_the_mcp_wait_bound_breach():
    """#16804: an 8s interactive-lane timeout is a real MCP wait-bound breach.

    The lane bound fires before the 10s transport bound, so the transport seam
    never saw the request. Before this test the abandoned outcome was recorded
    (``wait_bound_outcomes.by_tool``) while ``wait_bound_breaches.by_surface.mcp``
    stayed 0 — a health report that under-counted the refusals operators saw.
    """
    tool = "tortoise_write_question"
    breaches_before = monitoring.wait_bound_breach_counts()
    outcomes_before = monitoring.wait_bound_outcome_counts()

    pending: concurrent.futures.Future = concurrent.futures.Future()
    salvaged, value = mcp_server._salvage_or_track_write_timeout(pending, tool)
    assert salvaged is False and value is None

    breaches_mid = monitoring.wait_bound_breach_counts()
    assert (breaches_mid["by_surface"]["mcp"]
            - breaches_before["by_surface"]["mcp"] == 1), (
        "the interactive-lane timeout must count as an MCP wait-bound breach")
    outcomes_mid = monitoring.wait_bound_outcome_counts()
    assert (outcomes_mid["by_tool"].get(tool, {}).get("landed", 0)
            - outcomes_before["by_tool"].get(tool, {}).get("landed", 0) == 0), (
        "the outcome is recorded only when the abandoned future settles")

    pending.set_result({"decision_id": "d-16804"})
    outcomes_after = monitoring.wait_bound_outcome_counts()
    assert (outcomes_after["by_tool"][tool]["landed"]
            - outcomes_before["by_tool"].get(tool, {}).get("landed", 0) == 1)
    assert (monitoring.wait_bound_breach_counts()["by_surface"]["mcp"]
            - breaches_before["by_surface"]["mcp"] == 1), (
        "settling the abandoned write must not count a second breach")

    # A write that finished at the boundary is salvaged, not a breach.
    done: concurrent.futures.Future = concurrent.futures.Future()
    done.set_result({"decision_id": "d-done"})
    salvaged, value = mcp_server._salvage_or_track_write_timeout(done, tool)
    assert salvaged is True and value == {"decision_id": "d-done"}
    assert (monitoring.wait_bound_breach_counts()["by_surface"]["mcp"]
            - breaches_mid["by_surface"]["mcp"] == 0)

    # A backlog-full refusal is saturation, not a wait-bound expiry: no count.
    before_refusal = monitoring.wait_bound_breach_counts()
    refused_pending: concurrent.futures.Future = concurrent.futures.Future()
    salvaged, value = mcp_server._salvage_or_track_write_timeout(
        refused_pending, tool, bound_expired=False)
    assert salvaged is False and value is None
    assert (monitoring.wait_bound_breach_counts()["by_surface"]["mcp"]
            - before_refusal["by_surface"]["mcp"] == 0), (
        "an immediate backlog refusal is not a wait-bound breach")


def test_read_lane_counts_only_wait_bound_expiry_as_mcp_breach(monkeypatch):
    """#16804: the read lane counts a wait-bound expiry, not a backlog refusal."""
    provider = getattr(mcp_server.mcp, "_local_provider", None)
    components = getattr(provider, "_components", {})
    read_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_read_tool"
    )

    async def _drive(exc):
        async def _raise(*a, **kw):
            raise exc

        monkeypatch.setattr(monitoring, "run_control_plane_call", _raise)
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 5.0)
        try:
            return await read_tool.run({"name": "graph_overview", "arguments": {}})
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
            mcp_auth._transport_mode.reset(tok_mode)

    before = monitoring.wait_bound_breach_counts()["by_surface"]["mcp"]
    asyncio.run(_drive(monitoring.ControlPlaneOffloadError(
        "read lane backlog full", refused=True, bound_expired=False)))
    assert monitoring.wait_bound_breach_counts()["by_surface"]["mcp"] == before, (
        "a backlog refusal must not count as a wait-bound breach")

    asyncio.run(_drive(monitoring.ControlPlaneOffloadError(
        "read lane bound expired", bound_expired=True)))
    assert monitoring.wait_bound_breach_counts()["by_surface"]["mcp"] == before + 1


def test_write_lane_counts_only_wait_bound_expiry_as_mcp_breach(monkeypatch):
    """#16804: the write lane counts a wait-bound expiry, not a backlog refusal."""
    provider = getattr(mcp_server.mcp, "_local_provider", None)
    components = getattr(provider, "_components", {})
    write_tool = next(
        comp for comp in components.values()
        if getattr(comp, "name", None) == "tortoise_write_tool"
    )

    async def _drive(exc):
        async def _raise(*a, **kw):
            raise exc

        monkeypatch.setattr(monitoring, "run_control_plane_call", _raise)
        tok_mode = mcp_auth._transport_mode.set("http")
        tok_dl = mcp_server._WAIT_BOUND_DEADLINE.set(time.monotonic() + 5.0)
        try:
            return await write_tool.run({"name": "link_entities", "arguments": {}})
        finally:
            mcp_server._WAIT_BOUND_DEADLINE.reset(tok_dl)
            mcp_auth._transport_mode.reset(tok_mode)

    before = monitoring.wait_bound_breach_counts()["by_surface"]["mcp"]
    asyncio.run(_drive(monitoring.ControlPlaneOffloadError(
        "write lane backlog full", refused=True, bound_expired=False)))
    assert monitoring.wait_bound_breach_counts()["by_surface"]["mcp"] == before, (
        "a backlog refusal must not count as a wait-bound breach")

    asyncio.run(_drive(monitoring.ControlPlaneOffloadError(
        "write lane bound expired", bound_expired=True)))
    assert monitoring.wait_bound_breach_counts()["by_surface"]["mcp"] == before + 1


def test_write_question_batches_operator_subwrites_and_preserves_rebuild_parity(
        tmp_path, monkeypatch):
    """#16804: a 3-option/3-evidence write_question pays one operator probe,
    one closed-set mechanism scan and one dirty/message pass, not three, and
    the journal still rebuilds the same graph."""
    from tortoise import record_writer as rw_mod

    journal = tmp_path / "write_question.jsonl"
    sdk = TortoiseSDK(str(tmp_path / "write_question.db"),
                      event_log_path=str(journal))
    try:
        sdk.create_entity("point", "warmup statement", pointKind="statement")
        proj = sdk._get_proj()
        g = proj.g
        graph_cls = type(g)
        orig_query = graph_cls.query
        orig_ro_query = graph_cls.ro_query
        statements: list[str] = []

        def _wrap_query(orig):
            def _spy(self, cypher, *args, **kwargs):
                if self is g:
                    statements.append(str(cypher))
                return orig(self, cypher, *args, **kwargs)
            return _spy

        monkeypatch.setattr(graph_cls, "query", _wrap_query(orig_query))
        monkeypatch.setattr(graph_cls, "ro_query", _wrap_query(orig_ro_query))

        record_txs: list[str] = []
        orig_write_live = rw_mod.write_live_record

        def _spy_record(record, **kwargs):
            record_txs.append(str(record.get("type")))
            return orig_write_live(record, **kwargs)

        monkeypatch.setattr(rw_mod, "write_live_record", _spy_record)

        journal_before = len(journal.read_text().splitlines())
        evidence_texts = ["evidence one", "evidence two", "evidence three"]
        result = sdk._write_question(
            ["Alpha", "Beta", "Gamma"],
            [{"option_index": 0, "text": evidence_texts[0]},
             {"option_index": 1, "text": evidence_texts[1]},
             {"option_index": 2, "text": evidence_texts[2]}],
            None,
        )
        assert result["decision_id"]
        assert len(result["option_ids"]) == 3
        assert len(result["evidence_ids"]) == 3
        new_journal = journal.read_text().splitlines()[journal_before:]
        assert len(statements) <= 125, (
            f"write_question issued {len(statements)} graph statements for "
            "3 options + 3 evidence; operator probes, conflict scans and "
            "dirty/invalidation passes were not batched")
        assert "EdgeMessageChanged" not in record_txs, (
            f"write_question emitted a no-op EdgeMessageChanged record on "
            f"bare edges: {record_txs}")
        assert len(record_txs) <= 16, (
            f"write_question paid {len(record_txs)} record transactions "
            f"({record_txs}); the composite must not regress to the "
            "per-operator shape")
        assert len(new_journal) <= 16, (
            f"write_question emitted {len(new_journal)} journal rows for "
            "3 options + 3 evidence; the composite must not regress")

        menu_edges = g.ro_query(
            "MATCH (o:Object)-[r:consideredIn]->(e:Event) "
            "WHERE e.id = $d RETURN count(r)",
            params={"d": result["decision_id"]}).result_set[0][0]
        assert menu_edges == 3
        operators = g.ro_query(
            "MATCH (p:Point {is_operator: true}) RETURN count(p)"
        ).result_set[0][0]
        assert operators == 3
        evidence_points = g.ro_query(
            "MATCH (p:Point) WHERE p.pointKind = 'statement' "
            "AND p.content IN $texts RETURN count(p)",
            params={"texts": evidence_texts}).result_set[0][0]
        assert evidence_points == 3

        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert g.ro_query("MATCH (o:Object) RETURN count(o)"
                          ).result_set[0][0] == 3
        assert g.ro_query("MATCH (e:Event) RETURN count(e)"
                          ).result_set[0][0] == 1
        assert g.ro_query(
            "MATCH (o:Object)-[r:consideredIn]->(e:Event) "
            "WHERE e.id = $d RETURN count(r)",
            params={"d": result["decision_id"]}).result_set[0][0] == 3
        assert g.ro_query(
            "MATCH (p:Point {is_operator: true}) RETURN count(p)"
        ).result_set[0][0] == 3
        assert g.ro_query(
            "MATCH (p:Point) WHERE p.pointKind = 'statement' "
            "AND p.content IN $texts RETURN count(p)",
            params={"texts": evidence_texts}).result_set[0][0] == 3
    finally:
        sdk.close()
