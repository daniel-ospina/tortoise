"""Shared cross-machine coordination primitives (#17954).

These tests prove the contract of `tortoise.hosted_coordination` against the
in-memory `FakeControlPlane` (which emulates the RPCs the migration defines):

  * a KV entry is single-use across two "machines" sharing one row store;
  * an expired entry is invisible to both get and consume;
  * a shared lock excludes a second machine while held, is fenced on the owner
    for release (a stale holder cannot release a newer owner's lease), and can
    be taken over once its TTL expires;
  * a one-shot daemon lease has exactly one winner;
  * an unreachable store raises `CoordinationUnavailable` (never "acquired" or
    "absent").
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tests.fake_control_plane import ErrorControlPlane, FakeControlPlane
from tortoise import hosted_coordination as hc


def _past() -> str:
    return (datetime.now(UTC) - timedelta(seconds=5)).isoformat()


# ── KV: single-use across machines ─────────────────────────────────────────


def test_kv_put_and_consume_is_single_use_across_machines():
    shared = FakeControlPlane()

    async def run():
        await hc.kv_put(
            "github_oauth_state", "state-1",
            {"org_id": "org_a", "org": "acme", "created_at": 10.0},
            ttl_s=60, client=shared)
        first, second = await asyncio.gather(
            hc.kv_consume("github_oauth_state", "state-1", client=shared),
            hc.kv_consume("github_oauth_state", "state-1", client=shared),
        )
        return first, second

    first, second = asyncio.run(run())
    assert [first, second].count(None) == 1, (
        "exactly one machine may consume a single-use state")
    payload = first if first is not None else second
    assert payload["org_id"] == "org_a" and payload["org"] == "acme"


def test_kv_get_and_consume_ignore_an_expired_row():
    shared = FakeControlPlane(tables={
        "hosted_coordination_kv": [{
            "scope": "s", "kv_key": "k", "value": {"v": 1},
            "expires_at": _past(),
            "created_at": (datetime.now(UTC) - timedelta(seconds=60)).isoformat(),
        }]})

    async def run():
        got = await hc.kv_get("s", "k", client=shared)
        consumed = await hc.kv_consume("s", "k", client=shared)
        return got, consumed

    got, consumed = asyncio.run(run())
    assert got is None and consumed is None


def test_kv_put_rejects_blank_scope_or_key_and_null_value():
    shared = FakeControlPlane()

    async def run():
        with pytest.raises(ValueError):
            await hc.kv_put("", "k", {"v": 1}, ttl_s=10, client=shared)
        with pytest.raises(ValueError):
            await hc.kv_put("s", "", {"v": 1}, ttl_s=10, client=shared)
        with pytest.raises(ValueError):
            await hc.kv_put("s", "k", None, ttl_s=10, client=shared)
        with pytest.raises(ValueError):
            await hc.kv_put("s", "k", {"v": 1}, ttl_s=0, client=shared)

    asyncio.run(run())
    assert shared.tables.get("hosted_coordination_kv", []) == []


def test_kv_raises_coordination_unavailable_when_store_is_down():
    down = ErrorControlPlane()

    async def run():
        with pytest.raises(hc.CoordinationUnavailable):
            await hc.kv_consume("s", "k", client=down)
        with pytest.raises(hc.CoordinationUnavailable):
            await hc.kv_put("s", "k", {"v": 1}, ttl_s=10, client=down)

    asyncio.run(run())


# ── shared leases/locks ─────────────────────────────────────────────────────


def test_shared_lock_excludes_a_second_machine_until_released():
    shared = FakeControlPlane()

    async def run():
        machine_a = hc.SharedLock("provision:org_a", ttl_s=30,
                                  wait_s=0.1, poll_s=0.01, client=shared)
        machine_b = hc.SharedLock("provision:org_a", ttl_s=30,
                                  wait_s=0.1, poll_s=0.01, client=shared)
        await machine_a.acquire()
        with pytest.raises(hc.CoordinationUnavailable):
            await machine_b.acquire()
        await machine_a.release()
        assert await machine_b.acquire() is True
        await machine_b.release()

    asyncio.run(run())


def test_shared_lock_takeover_after_expiry_and_owner_fenced_release():
    shared = FakeControlPlane()

    async def run():
        machine_a = hc.SharedLock("invite:org_a", ttl_s=30, wait_s=0.1,
                                  poll_s=0.01, client=shared)
        await machine_a.acquire()
        # Age A's lease past its expiry without waiting on wall clock.
        row = shared.tables["hosted_coordination_locks"][0]
        row["expires_at"] = _past()
        machine_b = hc.SharedLock("invite:org_a", ttl_s=30, wait_s=0.1,
                                  poll_s=0.01, client=shared)
        assert await machine_b.acquire() is True
        # A's late release is fenced on the owner token and must not drop B.
        await machine_a.release()
        rows = shared.tables["hosted_coordination_locks"]
        assert len(rows) == 1 and rows[0]["owner"] == machine_b._owner
        await machine_b.release()
        assert shared.tables["hosted_coordination_locks"] == []

    asyncio.run(run())


def test_try_lease_has_exactly_one_winner_and_reacquires_after_expiry():
    shared = FakeControlPlane()

    async def run():
        a = await hc.try_lease("daemon_step:x", ttl_s=60, client=shared)
        b = await hc.try_lease("daemon_step:x", ttl_s=60, client=shared)
        return a, b

    first, second = asyncio.run(run())
    assert (first, second) == (True, False)
    # Expire the lease: the next daemon pass can win it again.
    shared.tables["hosted_coordination_locks"][0]["expires_at"] = _past()
    assert asyncio.run(
        hc.try_lease("daemon_step:x", ttl_s=60, client=shared)) is True


def test_shared_lock_fails_closed_on_non_boolean_answer():
    class _WeirdClient:
        def rpc_value(self, fn, body=None):
            return None

    async def run():
        lock = hc.SharedLock("k", wait_s=0, client=_WeirdClient())
        with pytest.raises(hc.CoordinationUnavailable):
            await lock.acquire()

    asyncio.run(run())


def test_shared_lock_fails_closed_when_store_is_down():
    down = ErrorControlPlane()

    async def run():
        lock = hc.SharedLock("k", wait_s=0, client=down)
        with pytest.raises(hc.CoordinationUnavailable):
            await lock.acquire()
        with pytest.raises(hc.CoordinationUnavailable):
            await hc.try_lease("lease", ttl_s=10, client=down)
        with pytest.raises(hc.CoordinationUnavailable):
            hc.try_lease_sync("lease", ttl_s=10, client=down)

    asyncio.run(run())


# ── local fallback ─────────────────────────────────────────────────────────


def test_local_single_use_store_expires_and_consumes_once():
    clock = [1000.0]
    store = hc.LocalSingleUseStore(clock=lambda: clock[0])
    store.put("s", "k", {"v": 1}, ttl_s=10)
    assert store.get("s", "k") == {"v": 1}
    assert store.consume("s", "k") == {"v": 1}
    assert store.consume("s", "k") is None
    store.put("s", "exp", {"v": 2}, ttl_s=10)
    clock[0] += 11
    assert store.get("s", "exp") is None
    assert store.consume("s", "exp") is None


def test_shared_armed_follows_control_plane_mode(monkeypatch):
    from tortoise import supabase_control as sc

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    assert hc.shared_armed() is True
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    assert hc.shared_armed() is False


# ── hosted_api wiring (#17954) ─────────────────────────────────────────────


def _armed(monkeypatch, cp):
    """Put the hosted lane in Supabase-control-plane mode with `cp`."""
    from tortoise import supabase_control as sc

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)


def test_github_oauth_state_is_consumed_across_machines(monkeypatch):
    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    monkeypatch.setattr(ha, "_GITHUB_STATES", {})
    _armed(monkeypatch, shared)

    async def run():
        await ha._store_github_oauth_state(
            "state-1", {"org_id": "o1", "org": "acme", "created_at": 1.0})
        # Simulate a callback landing on another machine: its local dict is empty.
        monkeypatch.setattr(ha, "_GITHUB_STATES", {})
        return await ha._consume_github_oauth_state("state-1")

    got = asyncio.run(run())
    assert got["org_id"] == "o1"
    # The shared row was consumed atomically; a second callback gets 404 state.
    assert asyncio.run(ha._consume_github_oauth_state("state-1")) is None
    assert shared.tables.get("hosted_coordination_kv", []) == []


def test_github_oauth_state_keeps_local_fallback_when_store_is_not_armed(
        monkeypatch):
    import tortoise.hosted_api as ha
    from tortoise import supabase_control as sc

    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    monkeypatch.setattr(ha, "_GITHUB_STATES", {})

    async def run():
        await ha._store_github_oauth_state("local-1", {"org_id": "o1"})
        return await ha._consume_github_oauth_state("local-1")

    assert asyncio.run(run()) == {"org_id": "o1"}
    assert ha._GITHUB_STATES == {}


def test_drill_cooldown_is_a_shared_lease_when_armed(monkeypatch):
    from fastapi import HTTPException

    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    monkeypatch.setattr(ha, "_LAST_DRILL_AT", 0.0)

    asyncio.run(ha._reserve_drill_cooldown())
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._reserve_drill_cooldown())
    assert excinfo.value.status_code == 429
    assert any(fn == "hosted_lock_acquire"
               for fn, _b in shared.rpc_calls)


def test_drill_cooldown_fails_closed_when_shared_store_is_down(monkeypatch):
    from fastapi import HTTPException

    import tortoise.hosted_api as ha

    _armed(monkeypatch, ErrorControlPlane())
    monkeypatch.setattr(ha, "_LAST_DRILL_AT", 0.0)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(ha._reserve_drill_cooldown())
    assert excinfo.value.status_code == 503


def test_guarded_step_runs_on_one_machine_only(monkeypatch):
    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    ran: list[str] = []

    async def step():
        ran.append("ran")

    async def run():
        # Machine A already holds this step's lease for the interval.
        await hc.try_lease("daemon_step:test sweep", ttl_s=60, client=shared)
        await ha._guarded_step("test sweep", step, lease_ttl_s=60)
        assert ran == []
        # Expire A's lease (a dead holder) — the next pass wins it and runs.
        for row in shared.tables["hosted_coordination_locks"]:
            row["expires_at"] = _past()
        await ha._guarded_step("test sweep", step, lease_ttl_s=60)
        assert ran == ["ran"]

    asyncio.run(run())


def test_org_create_lock_is_shared_when_armed(monkeypatch):
    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)

    async def run():
        a = ha._org_create_lock("user-1")
        b = ha._org_create_lock("user-1")
        assert isinstance(a, hc.SharedLock) and isinstance(b, hc.SharedLock)
        async with a:
            with pytest.raises(hc.CoordinationUnavailable):
                await b.acquire(timeout=0.05)

    asyncio.run(run())


def test_watcher_thread_poll_gate_skips_poll_when_not_leader():
    from tortoise.backup_watcher import WatcherThread

    polled: list[int] = []
    gate_calls: list[int] = []

    class _Watcher:
        def poll(self):
            polled.append(1)

    class _Stop:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            return self.calls >= 3

        def wait(self, _t):
            self.calls += 1

    def gate():
        gate_calls.append(1)
        return False

    thread = WatcherThread(_Watcher(), interval_seconds=1, poll_gate=gate)
    thread._stop = _Stop()
    thread._loop()
    assert polled == []
    assert len(gate_calls) >= 1


def test_multi_machine_ledger_is_declared_and_non_vacuous():
    from tortoise import worker_topology as wt

    assert wt.MULTI_MACHINE_GUARDS
    assert len(wt.MULTI_MACHINE_GUARDS) >= 8
    joined = "\n".join(wt.MULTI_MACHINE_GUARDS)
    for token in ("/data/ingest", "/data/events", "/data/idempotency",
                  "_INDEX_JOBS", "_DREAM_QUEUES", "rate-limit"):
        assert token in joined, f"multi-machine ledger omits {token}"
    for row in wt.MULTI_MACHINE_GUARDS:
        assert "__" not in row
