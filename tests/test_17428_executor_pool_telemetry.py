"""#17428: default executor sizing, bounded record sockets, telemetry streams.

Three Track A reliability bounds on the hosted API:

* the default asyncio executor is explicitly sized above CPython's 5 threads on
  1-vCPU machines and shut down safely on lifespan exit/re-entry;
* concurrent borrowed `psycopg2` record connections are bounded with a bounded
  wait (no unbounded sockets, no pool-exhaustion errors under a 50-request
  burst);
* FalkorDB `telemetry{...}` Redis Streams are trimmed with `MAXLEN ~` and
  orphan streams are expired without wiping the active recent window.
"""

from __future__ import annotations

import asyncio
import fnmatch
import socket
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import tortoise.hosted_api as ha_mod
import tortoise.monitoring as mon
from tortoise import record_writer as rw

_DSN = "postgresql://record@127.0.0.1/db"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _quiet_boot_sweeps() -> None:
    return None


async def _quiet_prewarm() -> None:
    return None


def _quick_probe() -> dict:
    return {"ok": True, "observed": True, "latency_ms": 0.0, "error": None}


def _prepare_lifespan(monkeypatch) -> None:
    monkeypatch.setattr(ha_mod, "_run_boot_sweeps", _quiet_boot_sweeps)
    monkeypatch.setattr(ha_mod, "_first_contact_prewarm", _quiet_prewarm)
    monkeypatch.setattr(ha_mod, "_probe_db", _quick_probe)
    monkeypatch.setattr(ha_mod, "event_retention_interval", lambda *a, **k: 86400.0)
    monkeypatch.setattr(
        ha_mod._monitoring, "telemetry_stream_sweep_interval_s",
        lambda: 86400.0)
    monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "0")
    monkeypatch.setenv("TORTOISE_EMBEDDER_WARMUP", "0")
    monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", str(_free_port()))


def _test_app(monkeypatch) -> FastAPI:
    _prepare_lifespan(monkeypatch)
    return FastAPI(lifespan=ha_mod._lifespan)


# ════════════════════════════════════════════════════════════════════════════
# (a) Default asyncio executor sizing / env override / shutdown + re-entry
# ════════════════════════════════════════════════════════════════════════════


def test_default_executor_is_above_five_threads_on_one_cpu(monkeypatch):
    monkeypatch.delenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, raising=False)
    monkeypatch.setattr(ha_mod.os, "cpu_count", lambda: 1)

    loop = asyncio.new_event_loop()
    try:
        executor = ha_mod._install_default_executor(loop)
        assert isinstance(executor, ThreadPoolExecutor)
        assert executor._max_workers > 5
        assert loop._default_executor is executor

        barrier = threading.Barrier(8)

        async def _run():
            await asyncio.gather(*(
                asyncio.to_thread(_wait_barrier, barrier, 5.0)
                for _ in range(8)
            ))

        loop.run_until_complete(_run())
    finally:
        ha_mod._shutdown_default_executor(loop)
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def _wait_barrier(barrier: threading.Barrier, timeout: float) -> bool:
    barrier.wait(timeout)
    return True


def test_default_executor_honours_env_override_and_bounds(monkeypatch):
    monkeypatch.setenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, "24")
    assert ha_mod._resolve_default_executor_workers() == 24
    loop = asyncio.new_event_loop()
    try:
        executor = ha_mod._install_default_executor(loop)
        assert executor._max_workers == 24
    finally:
        ha_mod._shutdown_default_executor(loop)
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()

    monkeypatch.setenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, "1")
    assert ha_mod._resolve_default_executor_workers() == \
        ha_mod._DEFAULT_EXECUTOR_MIN_WORKERS
    monkeypatch.setenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, "9999")
    assert ha_mod._resolve_default_executor_workers() == \
        ha_mod._DEFAULT_EXECUTOR_MAX_WORKERS
    monkeypatch.setenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, "not-an-int")
    assert ha_mod._resolve_default_executor_workers() == \
        ha_mod._DEFAULT_EXECUTOR_DEFAULT_WORKERS


def test_default_executor_shutdown_leaves_loop_usable_for_re_entry(monkeypatch):
    monkeypatch.delenv(ha_mod._DEFAULT_EXECUTOR_WORKERS_ENV, raising=False)
    loop = asyncio.new_event_loop()
    try:
        first = ha_mod._install_default_executor(loop)
        ha_mod._shutdown_default_executor(loop)
        assert getattr(first, "_shutdown", False) is True
        # The same still-running loop must not be poisoned by a shut-down
        # default executor: to_thread works, and a re-entry installs a new pool.
        assert loop.run_until_complete(asyncio.to_thread(lambda: 42)) == 42

        second = ha_mod._install_default_executor(loop)
        assert second is not first
        assert loop.run_until_complete(asyncio.to_thread(lambda: 7)) == 7
        ha_mod._shutdown_default_executor(loop)
        assert getattr(second, "_shutdown", False) is True
    finally:
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


def test_lifespan_installs_and_shuts_down_default_executor_across_reentry(
        monkeypatch):
    installed: list[ThreadPoolExecutor] = []
    real_install = ha_mod._install_default_executor

    def spy_install(loop=None):
        executor = real_install(loop)
        installed.append(executor)
        return executor

    monkeypatch.setattr(ha_mod, "_install_default_executor", spy_install)
    app = _test_app(monkeypatch)

    with TestClient(app):
        pass
    assert len(installed) == 1
    assert installed[0]._max_workers > 5
    assert getattr(installed[0], "_shutdown", False) is True

    with TestClient(app):
        pass
    assert len(installed) == 2
    assert installed[1] is not installed[0]
    assert installed[1]._max_workers > 5
    assert getattr(installed[1], "_shutdown", False) is True


# ════════════════════════════════════════════════════════════════════════════
# (b) Bounded concurrent psycopg2 record connections
# ════════════════════════════════════════════════════════════════════════════


class _FakeConn:
    def __init__(self) -> None:
        self.closed = 0
        self.info = SimpleNamespace(transaction_status=0)
        self.autocommit = False

    def close(self) -> None:
        self.closed = 1


@pytest.fixture
def _fake_record_driver(monkeypatch):
    state = {"active": 0, "max_active": 0, "connects": 0}
    lock = threading.Lock()

    def connect(_dsn: str, **_kwargs):
        with lock:
            state["connects"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        time.sleep(0.005)

        class _TrackedConn(_FakeConn):
            def close(inner) -> None:
                if inner.closed:
                    return
                super().close()
                with lock:
                    state["active"] -= 1

        return _TrackedConn()

    monkeypatch.setitem(sys.modules, "psycopg2",
                        types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(rw, "_transaction_statuses", lambda: (0, 4))
    monkeypatch.setattr(rw, "_IDLE_CONNECTIONS", {})
    monkeypatch.setattr(rw, "_ACTIVE_RECORD_CONNECTIONS", 0)
    yield state
    rw._release_pooled_connections()
    monkeypatch.setattr(rw, "_ACTIVE_RECORD_CONNECTIONS", 0)


def test_record_connection_cap_bounds_concurrent_borrows(monkeypatch,
                                                         _fake_record_driver):
    monkeypatch.setenv(rw.RECORD_MAX_CONCURRENT_CONNECTIONS_ENV, "5")
    monkeypatch.setenv(rw.RECORD_CONNECTION_WAIT_SECONDS_ENV, "5")
    state = _fake_record_driver
    active = 0
    max_active = 0
    lock = threading.Lock()
    errors: list[BaseException] = []

    def worker():
        nonlocal active, max_active
        try:
            handle = rw._default_connect(_DSN)
            try:
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.02)
                with lock:
                    active -= 1
            finally:
                handle.close()
        except BaseException as exc:  # pragma: no cover - failure detail
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=50) as pool:
        list(pool.map(lambda _i: worker(), range(50)))

    assert errors == [], f"50-request burst produced errors: {errors[:3]!r}"
    assert max_active <= 5, f"active borrows exceeded cap: {max_active}"
    assert state["max_active"] <= 5


def test_record_connection_cap_backpressure_is_bounded(monkeypatch,
                                                       _fake_record_driver):
    monkeypatch.setenv(rw.RECORD_MAX_CONCURRENT_CONNECTIONS_ENV, "1")
    monkeypatch.setenv(rw.RECORD_CONNECTION_WAIT_SECONDS_ENV, "0.05")

    held = rw._default_connect(_DSN)
    try:
        started = time.monotonic()
        with pytest.raises(rw.RecordConnectionBusyError):
            rw._default_connect(_DSN)
        elapsed = time.monotonic() - started
        assert elapsed < 2.0, f"backpressure wait was not bounded: {elapsed}s"
    finally:
        held.close()
    # Once the slot is released, the next borrow succeeds.
    after = rw._default_connect(_DSN)
    after.close()


def test_50_request_burst_does_not_starve_health(monkeypatch,
                                                 _fake_record_driver):
    monkeypatch.setenv(rw.RECORD_MAX_CONCURRENT_CONNECTIONS_ENV, "12")
    monkeypatch.setenv(rw.RECORD_CONNECTION_WAIT_SECONDS_ENV, "5")
    app = _test_app(monkeypatch)
    burst_outcomes: dict[str, object] = {}

    async def burst_route():
        def borrow(_i: int) -> None:
            handle = rw._default_connect(_DSN)
            try:
                time.sleep(0.03)
            finally:
                handle.close()

        errors: list[BaseException] = []

        async def one(i: int) -> None:
            try:
                await asyncio.to_thread(borrow, i)
            except BaseException as exc:  # pragma: no cover - failure detail
                errors.append(exc)

        await asyncio.gather(*(one(i) for i in range(50)))
        burst_outcomes["errors"] = errors
        burst_outcomes["max_active"] = _fake_record_driver["max_active"]
        return {"ok": True, "errors": len(errors)}

    app.add_api_route("/health", ha_mod.health, methods=["GET"])
    app.add_api_route("/__test_17428_burst", burst_route, methods=["GET"])

    with TestClient(app) as client:
        result: dict[str, object] = {}

        def run_burst():
            result["response"] = client.get("/__test_17428_burst")

        thread = threading.Thread(target=run_burst)
        thread.start()
        # Wait until the burst is actually under way, then check /health.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if _fake_record_driver["active"]:
                break
            time.sleep(0.005)
        started = time.monotonic()
        health = client.get("/health")
        latency = time.monotonic() - started
        thread.join(timeout=10.0)

        assert health.status_code == 200
        assert latency < 1.0, f"/health starved during burst: {latency:.3f}s"
        assert result["response"].status_code == 200
        assert burst_outcomes["errors"] == []
        assert int(burst_outcomes["max_active"]) <= 12


# ════════════════════════════════════════════════════════════════════════════
# (c) FalkorDB telemetry{...} Redis Streams policy
# ════════════════════════════════════════════════════════════════════════════


class _FakeRedis:
    def __init__(self) -> None:
        self.keys: dict[str, str] = {}
        self.streams: dict[str, list[tuple[str, str]]] = {}
        self.ttls: dict[str, int] = {}
        self.commands: list[tuple] = []
        self.failures: dict[str, Exception] = {}

    def add_stream(self, key: str, entries: int) -> None:
        self.keys[key] = "stream"
        self.streams[key] = [(f"{i}-0", f"v{i}") for i in range(entries)]

    def execute_command(self, *args):
        self.commands.append(args)
        verb = str(args[0]).upper()
        if verb in self.failures:
            raise self.failures[verb]
        if verb == "SCAN":
            pattern = str(args[3])
            keys = [k for k in sorted(self.keys)
                    if fnmatch.fnmatchcase(k, pattern)]
            return [b"0", [k.encode() for k in keys]]
        if verb == "TYPE":
            key = str(args[1])
            return (self.keys.get(key, "none")).encode()
        if verb == "XTRIM":
            key, mode, op, cap = str(args[1]), str(args[2]), str(args[3]), int(args[4])
            assert mode == "MAXLEN" and op == "~"
            entries = self.streams.get(key, [])
            removed = max(0, len(entries) - cap)
            self.streams[key] = entries[-cap:] if cap else []
            return removed
        if verb == "EXISTS":
            return 1 if str(args[1]) in self.keys else 0
        if verb == "TTL":
            return self.ttls.get(str(args[1]), -1)
        if verb == "EXPIRE":
            key = str(args[1])
            if key not in self.keys:
                return 0
            self.ttls[key] = int(args[2])
            return 1
        if verb == "PERSIST":
            self.ttls.pop(str(args[1]), None)
            return 1
        raise AssertionError(f"unexpected command: {args!r}")


def test_telemetry_sweep_trims_maxlen_and_expires_orphans(monkeypatch):
    redis = _FakeRedis()
    redis.keys["g1"] = "graphdata"
    redis.add_stream("telemetry{g1}", 500)
    redis.add_stream("telemetry{orphan}", 300)
    redis.keys["telemetry{notastream}"] = "string"

    monkeypatch.setenv(mon.TELEMETRY_STREAM_MAXLEN_ENV, "100")
    monkeypatch.setenv(mon.TELEMETRY_STREAM_ORPHAN_TTL_ENV, "3600")

    summary = mon.trim_telemetry_streams(redis)

    assert summary["trimmed"] == 2
    assert summary["orphans_expired"] == 1
    assert summary["errors"] == 0
    assert ("XTRIM", "telemetry{g1}", "MAXLEN", "~", 100) in redis.commands
    assert ("XTRIM", "telemetry{orphan}", "MAXLEN", "~", 100) in redis.commands
    assert ("XTRIM", "telemetry{notastream}", "MAXLEN", "~", 100) not in redis.commands

    live = redis.streams["telemetry{g1}"]
    assert len(live) <= 100
    assert live[-1][1] == "v499", "active observability window (newest) was wiped"
    assert "telemetry{g1}" not in redis.ttls

    orphan = redis.streams["telemetry{orphan}"]
    assert len(orphan) <= 100
    assert redis.ttls["telemetry{orphan}"] == 3600

    # A second pass must NOT extend an already-set orphan expiry.
    expire_calls = [c for c in redis.commands if c[0] == "EXPIRE"]
    mon.trim_telemetry_streams(redis)
    assert len([c for c in redis.commands if c[0] == "EXPIRE"]) == len(expire_calls)
    assert redis.ttls["telemetry{orphan}"] == 3600


def test_telemetry_sweep_persists_stream_when_graph_reappears(monkeypatch):
    redis = _FakeRedis()
    redis.add_stream("telemetry{g2}", 20)
    redis.ttls["telemetry{g2}"] = 3600  # previously orphaned
    redis.keys["g2"] = "graphdata"

    monkeypatch.setenv(mon.TELEMETRY_STREAM_MAXLEN_ENV, "100")
    summary = mon.trim_telemetry_streams(redis)

    assert summary["errors"] == 0
    assert ("PERSIST", "telemetry{g2}") in redis.commands
    assert "telemetry{g2}" not in redis.ttls


def test_telemetry_zero_ttl_is_preserved_not_treated_as_no_expiry(monkeypatch):
    redis = _FakeRedis()
    redis.add_stream("telemetry{g4}", 10)
    redis.ttls["telemetry{g4}"] = 0  # active key with <1s remaining
    redis.keys["g4"] = "graphdata"
    redis.add_stream("telemetry{orphan0}", 10)
    redis.ttls["telemetry{orphan0}"] = 0  # orphan already expiring

    monkeypatch.setenv(mon.TELEMETRY_STREAM_MAXLEN_ENV, "100")
    summary = mon.trim_telemetry_streams(redis)

    assert summary["errors"] == 0
    assert ("PERSIST", "telemetry{g4}") in redis.commands
    assert "telemetry{g4}" not in redis.ttls
    assert ("EXPIRE", "telemetry{orphan0}", 300) not in redis.commands
    assert redis.ttls["telemetry{orphan0}"] == 0


def test_telemetry_orphan_ttl_floor_is_at_least_one_sweep_interval(monkeypatch):
    monkeypatch.setenv(mon.TELEMETRY_STREAM_SWEEP_INTERVAL_ENV, "600")
    monkeypatch.setenv(mon.TELEMETRY_STREAM_ORPHAN_TTL_ENV, "60")
    assert mon.telemetry_stream_orphan_ttl_s() == 600

    redis = _FakeRedis()
    redis.add_stream("telemetry{orphan_fast}", 10)
    summary = mon.trim_telemetry_streams(redis)
    assert summary["orphans_expired"] == 1
    assert redis.ttls["telemetry{orphan_fast}"] == 600


def test_telemetry_stream_growth_stays_bounded_across_sweeps(monkeypatch):
    redis = _FakeRedis()
    redis.keys["g3"] = "graphdata"
    redis.add_stream("telemetry{g3}", 0)
    monkeypatch.setenv(mon.TELEMETRY_STREAM_MAXLEN_ENV, "50")

    for batch in range(10):
        redis.streams["telemetry{g3}"].extend(
            (f"{batch}-{i}", "x") for i in range(100))
        mon.trim_telemetry_streams(redis)
        assert len(redis.streams["telemetry{g3}"]) <= 50
    assert redis.streams["telemetry{g3}"][-1][0] == "9-99"


class NoPermissionError(Exception):
    """Stand-in for the optional redis-py exception."""


@pytest.fixture
def acl_redis():
    mon.reset_telemetry_stream_acl_state_for_tests()
    redis = _FakeRedis()
    redis.keys["active"] = "graphdata"
    for graph in ("active", "expiring", "orphan"):
        redis.add_stream(f"telemetry{{{graph}}}", 10)
    redis.ttls.update({"telemetry{active}": 70, "telemetry{expiring}": 90})
    try:
        yield redis
    finally:
        mon.reset_telemetry_stream_acl_state_for_tests()


def test_xtrim_acl_latches_and_preserves_ttl_policy(acl_redis, caplog):
    acl_redis.failures["XTRIM"] = NoPermissionError(
        "User Tortoise2 has no permissions to run the 'xtrim' command")

    first = mon.trim_telemetry_streams(acl_redis)
    second = mon.trim_telemetry_streams(acl_redis)

    verbs = [call[0] for call in acl_redis.commands]
    assert verbs.count("XTRIM") == 1
    assert first["orphans_expired"] == 1
    assert second["orphans_expired"] == 0
    assert verbs.count("EXISTS") == verbs.count("TTL") == 6
    assert verbs.count("EXPIRE") == verbs.count("PERSIST") == 1
    for summary in (first, second):
        assert summary["trimmed"] == summary["entries_removed"] == summary["errors"] == 0
        assert summary["noperm_skipped"] == 3

    warnings = [rec for rec in caplog.records
                if rec.name == mon.logger.name and rec.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "xtrim" in warnings[0].getMessage()
    assert "+xtrim" in warnings[0].getMessage()
    assert warnings[0].exc_info is None


@pytest.mark.parametrize(("verb", "skips"), [
    ("SCAN", 1), ("TYPE", 3), ("EXISTS", 3), ("TTL", 3),
    ("PERSIST", 1), ("EXPIRE", 1),
])
def test_other_acl_denials_latch(acl_redis, verb, skips):
    acl_redis.failures[verb] = RuntimeError(f"NOPERM {verb}")

    for _ in range(2):
        summary = mon.trim_telemetry_streams(acl_redis)
        assert summary["errors"] == 0
        if verb == "TTL":
            assert not any(call[0] in ("PERSIST", "EXPIRE") for call in acl_redis.commands)
            assert acl_redis.ttls == {"telemetry{active}": 70, "telemetry{expiring}": 90}
        assert summary["noperm_skipped"] == skips

    assert sum(call[0] == verb for call in acl_redis.commands) == 1


def test_non_acl_xtrim_failure_retries(acl_redis):
    acl_redis.failures["XTRIM"] = RuntimeError("boom")

    for _ in range(2):
        summary = mon.trim_telemetry_streams(acl_redis)
        assert summary["errors"] == 3
        assert summary["noperm_skipped"] == 0

    assert sum(call[0] == "XTRIM" for call in acl_redis.commands) == 6


def test_non_acl_scan_failure_propagates(acl_redis):
    acl_redis.failures["SCAN"] = ConnectionError("redis unavailable")
    with pytest.raises(ConnectionError, match="redis unavailable"):
        mon.trim_telemetry_streams(acl_redis)


def test_reset_clears_acl_latch(acl_redis):
    acl_redis.failures["XTRIM"] = NoPermissionError()
    assert mon.trim_telemetry_streams(acl_redis)["noperm_skipped"] == 3
    del acl_redis.failures["XTRIM"]
    mon.reset_telemetry_stream_acl_state_for_tests()

    summary = mon.trim_telemetry_streams(acl_redis)
    assert summary["trimmed"] == 3
    assert summary["noperm_skipped"] == 0
