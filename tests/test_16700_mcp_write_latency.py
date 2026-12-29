"""#16700 — interactive MCP writes must stay off the control-plane critical path.

Measured on live-v4 (29k nodes, capture 0/16): a single
``tortoise_create_entity`` ran 10-18 sequential Supabase control-plane round
trips on the response thread (link_entities 6), including 4-9 repeated
``organizations`` row reads, plus synchronous abuse/metering bookkeeping and a
duplicated pre-write dedup probe in the point arm. Under any control-plane
stall those serial calls breached the 10s transport wait bound while the write
landed server-side after the timeout.

These are coarse behavioural regressions:
1. one request reads the organizations row once (memo serves quota, metering,
   abuse and onboarding helpers), and a row-mutating write invalidates it;
2. auth carries the resolved storage allowance so the quota gate does not pay a
   second organizations read;
3. the hosted HTTP MCP lane returns the write response without waiting for
   post-write metering/abuse bookkeeping, while both still eventually run;
4. the write chokepoint keeps record-first ordering (journal append → record →
   cache fold) and publishes per-stage timings for ``/health.write_stages``;
5. the point arm resolves dedup through the writer's single answer instead of
   probing twice.
"""
from __future__ import annotations

import os
import time

import pytest

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")

from tortoise import (
    abuse,
    allowance_gate,
    live_write,
    mcp_auth,
    mcp_server,
    metering,
    monitoring,
    quota,
)
from tortoise import supabase_control as sc

ORG = "org_16700_latency"


def _org_row(**overrides):
    return {
        **{col: None for col in sc._QUOTA_SELECT},
        "id": ORG,
        "name": "Latency Test Org",
        "tier": "pro",
        "max_users": 10,
        "max_graphs": 10,
        "graph_size_cap": 100000,
        "max_points": 100000,
        "max_api_keys": 10,
        "ops_allowance": 100000,
        "email": "latency@example.test",
        "deleted_at": None,
        "graph_name": f"org_{ORG}",
        "subscription_id": "sub_16700",
        "current_period_start": "2026-12-01T00:00:00+00:00",
        "current_period_end": "2027-01-01T00:00:00+00:00",
        "subscription_status": "active",
        "customer_email": "latency@example.test",
        "grace_until": None,
        "auto_inject": True,
        "onboarding_state": {"onboarding_complete": True},
        "backup_enabled": False,
        "dashboard_key_login": True,
        **overrides,
    }


def _fake_plane(monkeypatch, **org_overrides):
    from tests.fake_control_plane import FakeControlPlane

    fake = FakeControlPlane()
    fake.seed("organizations", [_org_row(**org_overrides)])
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    return fake


def test_one_request_reads_the_org_row_once_and_invalidates_on_write(monkeypatch):
    fake = _fake_plane(monkeypatch)
    with sc.org_row_read_memo():
        limits = quota.resolve_org_limits(ORG)
        anchor = sc.org_metering_anchor(fake, ORG)
        auto_inject = sc.get_org_auto_inject(fake, ORG)
        onboarding = sc.org_onboarding_state(fake, ORG)
        ops = abuse.SupabaseAbuseStore(fake)._org_field(ORG, "ops_allowance")
        graph_name = sc.org_row_field(fake, ORG, "graph_name")

        assert limits["max_graph_storage_mb"] == 100
        assert anchor["subscription_id"] == "sub_16700"
        assert anchor["current_period_start"] == "2026-12-01T00:00:00+00:00"
        assert auto_inject is True
        assert onboarding["onboarding_complete"] is True
        assert ops == 100000
        assert graph_name == f"org_{ORG}"
        assert fake.query_count == 1, (
            "six organization-row reads within one request must share ONE "
            "primary-key read (#16700)")

        # A real row write invalidates the memo so the same request never serves
        # a stale onboarding snapshot after a PATCH.
        before = fake.query_count
        sc.update_onboarding_state(fake, ORG, {"onboarding_complete": False})
        again = sc.org_onboarding_state(fake, ORG)
        assert again["onboarding_complete"] is False
        assert fake.query_count == before + 2, (
            "one PATCH for the row write plus one re-read after invalidation")


def test_resolve_api_key_carries_allowance_without_a_second_lookup(monkeypatch):
    from tests.fake_control_plane import FakeControlPlane
    from tortoise.auth import lookup_hash

    fake = FakeControlPlane()
    fake.seed("organizations", [_org_row()])
    fake.seed("graphs", [{
        "id": "gid_default", "org_id": ORG, "namespace": f"org_{ORG}",
        "status": "active", "kind": "default", "auto_inject": True,
    }])
    token = "stub"
    fake.seed("api_keys", [{
        "id": "key_16700", "org_id": ORG, "key_prefix": "tt_16700",
        "lookup_hash": lookup_hash(token), "created_via": "dashboard",
        "created_by": None, "expires_at": None, "revoked_at": None,
        "enabled": True, "graph_id": None, "scopes": [],
        "delegation_depth": None, "created_by_key_id": None,
    }])
    monkeypatch.setattr(sc, "get_control_plane", lambda: fake)
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)

    resolved = sc.resolve_api_key(fake, token)
    assert resolved is not None
    assert resolved["max_graph_storage_mb"] == 100
    assert resolved[allowance_gate.CARRIED_MARKER_KEY] is True

    class _Boom:
        def __call__(self, *_a, **_k):
            raise AssertionError(
                "the resolver was called even though auth already carried "
                "the allowance (#16700)")

    assert allowance_gate.carry_resolved_allowances(
        resolved, resolver=_Boom()) is resolved


def test_http_mcp_write_returns_before_post_write_bookkeeping(monkeypatch):
    recorded = []
    org = "org_16700_http"
    tokens = [
        mcp_auth._transport_mode.set("http"),
        mcp_auth._current_org_id.set(org),
        mcp_auth._current_org_limits.set({"org_id": org, "tier": "pro"}),
    ]
    monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_abuse_off", lambda: False)

    def slow_meter(*a, **k):
        time.sleep(0.35)
        recorded.append(("metering", a, k))

    class _SlowEngine:
        def record_point_create(self, org_id, n=1):
            time.sleep(0.35)
            recorded.append(("abuse", org_id, n))

    monkeypatch.setattr(metering, "record_write_ops", slow_meter)
    monkeypatch.setattr(abuse, "get_engine", lambda: _SlowEngine())

    write = mcp_server._quota_gated(
        lambda *a, **k: {"node": {"id": "p1"}}, resource="points",
        abuse_weight=1)
    try:
        t0 = time.perf_counter()
        assert write() == {"node": {"id": "p1"}}
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.25, (
            f"the HTTP write waited {elapsed:.2f}s for post-write bookkeeping "
            "(two 0.35s stages) — it must return while they run on bounded "
            "lanes (#16700)")
        monitoring.control_plane_worker("metering").drain(timeout=5)
        monitoring.control_plane_worker("abuse").drain(timeout=5)
        assert len(recorded) == 2
        assert {r[0] for r in recorded} == {"metering", "abuse"}
        stages = monitoring.write_stage_latency_snapshot()
        for stage in ("quota", "write", "metering", "abuse"):
            assert stage in stages, stages
    finally:
        monitoring.control_plane_worker("metering").drain(timeout=5)
        monitoring.control_plane_worker("abuse").drain(timeout=5)
        for var, tok in reversed(list(zip((
                mcp_auth._transport_mode, mcp_auth._current_org_id,
                mcp_auth._current_org_limits), tokens, strict=True))):
            var.reset(tok)


def test_live_write_keeps_record_first_order_and_records_stages():
    order = []

    class _Log:
        def append(self, event):
            order.append("append")
            return 7

    class _Outcome:
        applied = True
        refusal = None
        events = 1
        first_seq = 7
        last_seq = 7

    def _project(record, seq, *, journal_skipped=False):
        order.append("record")
        return _Outcome()

    class _Projection:
        def apply(self, event, **kw):
            order.append("cache")

    result = live_write.write(
        {"type": "PointAdded", "id": "p1"},
        log=_Log(), project=_project, projection=_Projection(),
        tenant=("org_16700", "g_16700"),
    )
    assert order == ["append", "record", "cache"]
    assert result.applied is True and result.folded is True
    stages = monitoring.write_stage_latency_snapshot()
    for stage in ("live_append", "record_write", "cache_fold"):
        assert stage in stages, stages


def test_create_entity_point_resolves_dedup_once_not_twice(monkeypatch):
    """The container no longer runs the pre-write dedup probe before the writer.

    The old container probed `_resolve_dedup_hit` and then `_create_point`
    probed it again — two full hash + hash-less fallback scans per write.
    """
    from tortoise.sdk import TortoiseSDK

    ns = "test_16700_" + os.urandom(4).hex()
    sdk = TortoiseSDK(namespace=ns)
    try:
        calls: list[tuple] = []
        real_resolve = sdk._resolve_dedup_hit

        def spy_resolve(*a, **kw):
            calls.append(a)
            return real_resolve(*a, **kw)

        monkeypatch.setattr(sdk, "_resolve_dedup_hit", spy_resolve)
        first = sdk.create_entity(
            "point", "16700 dedup probe claim", pointKind="statement")
        assert first["identity"]["outcome"] == "minted"
        assert len(calls) == 1, (
            f"dedup was resolved {len(calls)} times for one put — "
            "the pre-probe must not run beside the writer's own resolution")
    finally:
        sdk.close()


def test_get_org_auto_inject_fails_closed_on_non_drift_error_under_memo(monkeypatch):
    """Under org_row_read_memo, a non-drift error on auto_inject must fail
    closed rather than turning AUTO_INJECT_UNREADABLE into True or caching
    synthetic additive defaults in the memo (#16702 review)."""
    fake = _fake_plane(monkeypatch, auto_inject=False)
    real_query = fake.query

    def flaky_query(table, *a, select=None, **kw):
        if table == "organizations" and select and "auto_inject" in select:
            raise RuntimeError("503 control plane temporarily unavailable")
        return real_query(table, *a, select=select, **kw)

    monkeypatch.setattr(fake, "query", flaky_query)

    with sc.org_row_read_memo():
        with pytest.raises(RuntimeError, match="503"):
            sc.get_org_auto_inject(fake, ORG)
        # Repeat call must also fail closed — AUTO_INJECT_UNREADABLE must not
        # have been written into the memo.
        with pytest.raises(RuntimeError, match="503"):
            sc.get_org_auto_inject(fake, ORG)
        # Meanwhile, actual DB-returned columns from the fallback rung are
        # still served from the memo without an extra query.
        before = fake.query_count
        assert sc.org_row_field(fake, ORG, "graph_name") == f"org_{ORG}"
        assert fake.query_count == before


def _run_choices(monkeypatch, body, *, mode="http", org=ORG):
    """Exercise the registered v2 write-lane tool, including its timeout boundary."""
    import asyncio

    tool = next(t for t in mcp_server.mcp._local_provider._components.values()
                if getattr(t, "name", None) == "tortoise_admin_tool")

    def _body(name: str = "manage_choices", arguments: dict | None = None,
              graph: str | None = None):
        return body()

    monkeypatch.setattr(tool, "fn", _body)

    async def run():
        transport = mcp_auth._transport_mode.set(mode)
        tenant = mcp_auth._current_org_id.set(org)
        try:
            return await tool.run({"name": "manage_choices", "arguments": {}})
        finally:
            mcp_auth._current_org_id.reset(tenant)
            mcp_auth._transport_mode.reset(transport)

    res = asyncio.run(run())
    sc = getattr(res, "structured_content", res)
    return sc


def test_byte_meter_does_not_block_either_same_org_write(monkeypatch):
    import threading

    _fake_plane(monkeypatch)
    entered, release, contended = (threading.Event() for _ in range(3))
    calls = []
    lock_for = metering._ask_meter_lock

    def observe_lock(org):
        lock = lock_for(org)
        if lock.locked():
            contended.set()
        return lock

    def blocked_rpc(cp, org, start, end, n_bytes, n_records):
        calls.append((org, n_bytes, n_records))
        entered.set()
        release.wait(5)

    monkeypatch.setattr(metering, "_ask_meter_lock", observe_lock)
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", blocked_rpc)

    def choices():
        for size in (11, 23):
            metering.record_postgres_bytes_written(ORG, n_bytes=size, n_records=1)
        return {"ok": True}

    try:
        for _ in range(2):
            assert _run_choices(monkeypatch, choices) == {"ok": True}
            assert entered.wait(2)
            assert calls == [(ORG, 34, 2)]
        assert contended.wait(2)
        assert calls == [(ORG, 34, 2)]
    finally:
        release.set()
        monitoring.control_plane_worker("metering").drain(timeout=10)
    assert calls == [(ORG, 34, 2)] * 2


def test_byte_batch_isolated_by_window_org_and_worker_exit(monkeypatch, caplog):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from tortoise import record_writer as rw

    _fake_plane(monkeypatch)
    calls, jobs = [], []
    jan, feb, mar = (datetime(2027, m, 1, tzinfo=UTC) for m in (1, 2, 3))
    first = metering.MeteringPeriod(jan, feb)
    second = metering.MeteringPeriod(feb, mar)
    windows = iter([first, None, second, first, first])

    def resolve(org, what):
        period = next(windows)
        if period is None:
            raise quota.QuotaCheckError("no window")
        return period

    def increment(cp, org, start, end, size, count):
        calls.append((org, start, end, size, count))
        if len(calls) == 1:
            raise TimeoutError("reply lost after increment")

    def submit(fn, *, pool, op):
        jobs.append((fn, pool))
        return True

    monkeypatch.setattr(metering, "_require_period", resolve)
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", increment)
    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", submit)

    def choices():
        for org, size in [(ORG, 13), (ORG, 999), (ORG, 14), ("other", 15)]:
            rw._record_written_bytes(org, SimpleNamespace(written_bytes=size, written_rows=1))
        return {"ok": True}

    assert _run_choices(monkeypatch, choices) == {"ok": True}
    assert not calls
    (flush, pool), = jobs
    assert pool == "metering"
    flush()
    assert "postgres byte metering write failed" in caplog.text
    assert calls == [
        (ORG, first.start_iso, first.end_iso, 13, 1),
        (ORG, second.start_iso, second.end_iso, 14, 1),
        ("other", first.start_iso, first.end_iso, 15, 1),
    ]
    assert metering.record_postgres_bytes_written(ORG, n_bytes=7)
    assert calls[-1] == (ORG, first.start_iso, first.end_iso, 7, 0)


def test_byte_batch_partial_failure_and_refused_submission(monkeypatch, caplog):
    from unittest.mock import Mock

    from tortoise import record_writer as rw

    _fake_plane(monkeypatch)
    rpc = Mock()
    refuse = Mock(return_value=False)
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", rpc)
    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", refuse)
    monkeypatch.setattr(rw, "_live_write_verdict", lambda **kw: (None, (ORG, "g"), None))
    monkeypatch.setattr(rw, "record_live_allocate", lambda: False)
    monkeypatch.setattr(rw, "_trip_live_breaker", lambda: None)
    good, bad = Mock(), Mock()
    bad.commit.side_effect = RuntimeError("commit refused")
    writes = [rw.RecordWrite(rw.RecordWriteOutcome.APPLIED, connection=conn,
                             written_bytes=size, written_rows=1)
              for conn, size in [(good, 7), (bad, 123)]]
    monkeypatch.setattr(rw, "_write_records_with_retry", Mock(side_effect=writes))

    with pytest.raises(RuntimeError, match="tool failed"), metering.batch_postgres_bytes():
        assert rw.write_live_record({"type": "PointAdded"}, seq=1).applied
        assert not rw.write_live_record({"type": "PointAdded"}, seq=2).applied
        assert not rpc.called
        raise RuntimeError("tool failed")
    refuse.assert_called_once()
    good.commit.assert_called_once()
    bad.commit.assert_called_once()
    rpc.assert_called_once()
    assert rpc.call_args.args[-2:] == (7, 1)
    assert "byte metering submission refused" in caplog.text


def test_byte_batch_preserves_validation_and_transport_exemptions(monkeypatch):
    from unittest.mock import Mock

    _fake_plane(monkeypatch)
    rpc, submit = Mock(), Mock()
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", rpc)
    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", submit)
    meter = metering.record_postgres_bytes_written
    with metering.batch_postgres_bytes():
        for size, count in [(-1, 1), (1, -1), (True, 1), (2, False)]:
            with pytest.raises(ValueError):
                meter(ORG, n_bytes=size, n_records=count)
        meter(ORG, n_bytes=0)
        meter(None, n_bytes=10)
        meter(ORG, n_bytes=10, _selfhost_transport=True)
    rpc.assert_not_called()

    def direct():
        return {"inline": bool(meter(ORG, n_bytes=8))}

    assert _run_choices(monkeypatch, direct, mode="stdio") == {"inline": True}
    rpc.assert_called_once()
    submit.assert_not_called()


def test_byte_batch_outlives_client_timeout(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    _fake_plane(monkeypatch)
    ready, finish = threading.Event(), threading.Event()
    rpc = Mock()
    jobs = []

    def choices():
        metering.record_postgres_bytes_written(ORG, n_bytes=11, n_records=1)
        ready.set()
        assert finish.wait(10)
        metering.record_postgres_bytes_written(ORG, n_bytes=19, n_records=1)
        return {"ok": True}

    async def timeout(fn, **kwargs):
        future = executor.submit(fn)
        assert ready.wait(5)
        raise monitoring.ControlPlaneOffloadError("deadline", in_flight=future)

    def enqueue(fn, **kwargs):
        jobs.append(fn)
        return True

    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", rpc)
    monkeypatch.setattr(monitoring, "run_control_plane_call", timeout)
    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", enqueue)
    monkeypatch.setattr(mcp_auth, "_cold_setup_ran_during", lambda *a: False)
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            receipt = _run_choices(monkeypatch, choices)
            assert receipt["code"] == "graph_unavailable" and not receipt["retryable"]
            assert not jobs and not rpc.called
        finally:
            finish.set()
    (flush,) = jobs
    flush()
    rpc.assert_called_once()
    assert rpc.call_args.args[-2:] == (30, 2)


def test_byte_batches_overlap_without_crossing_workers_or_leaking(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _fake_plane(monkeypatch)
    both_open = Barrier(2, timeout=10)
    jobs, calls = [], []

    def enqueue(fn, **kwargs):
        jobs.append(fn)
        return True

    def increment(cp, org, start, end, size, count):
        calls.append((org, size, count))

    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", enqueue)
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", increment)

    def worker(size):
        meter = metering.record_postgres_bytes_written
        with metering.batch_postgres_bytes():
            meter(ORG, n_bytes=size, n_records=1)
            both_open.wait()
            meter(ORG, n_bytes=size, n_records=1)
        # The same pool thread may serve an unrelated direct caller next.
        assert meter(ORG, n_bytes=size, n_records=1) is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, (3, 5)))
    assert sorted(calls) == [(ORG, 3, 1), (ORG, 5, 1)]
    assert len(jobs) == 2
    for flush in jobs:
        flush()
    assert sorted(calls[2:]) == [(ORG, 6, 2), (ORG, 10, 2)]


def test_byte_batch_distinguishes_hosted_selfhost_id_from_selfhost_transport(monkeypatch):
    from unittest.mock import Mock

    from tortoise.transport import _selfhost_transport

    _fake_plane(monkeypatch)
    rpc = Mock()
    submit = Mock(return_value=True)
    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", rpc)
    monkeypatch.setattr(monitoring, "submit_control_plane_best_effort", submit)

    def choices():
        for size in (11, 23):
            metering.record_postgres_bytes_written("selfhost", n_bytes=size, n_records=1)
        return {"ok": True}

    token = _selfhost_transport.set(True)
    try:
        assert _run_choices(monkeypatch, choices, org="selfhost") == {"ok": True}
    finally:
        _selfhost_transport.reset(token)
    submit.assert_not_called()
    rpc.assert_not_called()

    assert _run_choices(monkeypatch, choices, org="selfhost") == {"ok": True}
    rpc.assert_not_called()
    submit.assert_called_once()
    submit.call_args.args[0]()
    rpc.assert_called_once()
    assert rpc.call_args.args[1] == "selfhost"
    assert rpc.call_args.args[-2:] == (34, 2)


def test_byte_batch_cannot_block_gated_embed_for_hosted_selfhost_id(monkeypatch):
    import threading

    from tortoise import embed_metering

    _fake_plane(monkeypatch, id="selfhost")
    entered, release, expired = (threading.Event() for _ in range(3))
    embeddings = []

    def slow_rpc(*args):
        entered.set()
        if not release.wait(5):
            expired.set()

    def bill_embed(org, *args, **kwargs):
        embeddings.append((org, kwargs["calls"]))

    monkeypatch.setattr(sc, "metering_increment_postgres_bytes", slow_rpc)
    monkeypatch.setattr(metering, "_record_embedding_usage_locked", bill_embed)
    monkeypatch.setattr(metering, "record_write_ops", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **kw: None)

    def first():
        metering.record_postgres_bytes_written("selfhost", n_bytes=11, n_records=1)
        return {"ok": True}

    def second():
        embed_metering.note_encode(texts=1, chars=5, wall_ms=1)
        return {"ok": True}

    try:
        assert _run_choices(monkeypatch, first, org="selfhost") == {"ok": True}
        assert entered.wait(2)
        gated = mcp_server._quota_gated(second)
        assert _run_choices(monkeypatch, gated, org="selfhost") == {"ok": True}
        assert not expired.is_set()
        assert not embeddings
    finally:
        release.set()
        monitoring.control_plane_worker("metering").drain(timeout=10)
    assert embeddings == [("selfhost", 1)]
