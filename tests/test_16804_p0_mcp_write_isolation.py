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
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import os
import threading
from types import SimpleNamespace

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise import (
    hosted_api,
    mcp_auth,
    mcp_server,
    monitoring,
    quota,
)
from tortoise import (
    record_writer as rw,
)
from tortoise import (
    supabase_control as sc,
)


def _saturate_executors(loop: asyncio.AbstractEventLoop,
                        default_exec: concurrent.futures.ThreadPoolExecutor,
                        capture_exec: concurrent.futures.ThreadPoolExecutor):
    """Block every worker of BOTH default_exec and capture_exec until released."""
    release = threading.Event()
    total = default_exec._max_workers + capture_exec._max_workers
    started = threading.Barrier(total + 1)

    def _hold():
        started.wait(timeout=5.0)
        release.wait(timeout=10.0)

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

            # Bulk capture writes / commit_session route onto _CAPTURE_WRITE_EXECUTOR,
            # so parked LLM extractions on _CAPTURE_EXECUTOR cannot starve them.
            commit_thread = await asyncio.wait_for(
                hosted_api._run_off_loop(
                    hosted_api._CAPTURE_WRITE_EXECUTOR,
                    lambda: threading.current_thread().name,
                ),
                timeout=1.5,
            )
            assert "tortoise-capture-write" in commit_thread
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
                    "tortoise_create_entity",
                    {"type": "object", "name": "ServiceBulkhead"},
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
                        "tortoise_create_entity",
                        {"type": "object", "name": f"BulkheadTarget{i}"},
                    ),
                    timeout=3.0,
                )
                targets.append(r.structured_content["node"]["id"])

            src_id = payload_a["node"]["id"]
            # 5 concurrent MCP link_entities calls through real mcp.call_tool dispatch (#16742).
            link_results = await asyncio.wait_for(
                asyncio.gather(*[
                    mcp_server.mcp.call_tool(
                        "tortoise_link_entities",
                        {"relation": "dependsOn", "from_id": src_id, "to_id": tid},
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
                    "tortoise_write_question",
                    {
                        "options": ["Option Alpha", "Option Beta"],
                        "evidence": ["Alpha survives contention"],
                        "choice": 0,
                    },
                ),
                timeout=5.0,
            )
            assert not getattr(q_res, "is_error", False)
            assert (q_res.structured_content or {}).get("decision_id")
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
        lambda pool="auth": _FullWorker() if pool == "write" else monitoring.daemon_worker("tortoise-read", workers=2, max_backlog=16),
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
    monkeypatch.setattr(hosted_api, "_write_offload", asyncio.run(_run_or_refuse("write.create_point.onboarding")))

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

        def write_question(self, options, evidence, choice=None, **kw):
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
