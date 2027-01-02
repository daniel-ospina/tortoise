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
        rows = shared.tables["hosted_coordination_locks"]
        rows[0]["expires_at"] = _past()
        older = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        rows.extend(
            {"lock_key": f"expired:{index}", "owner": "old", "expires_at": older}
            for index in range(200)
        )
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


def test_kv_put_sync_writes_the_shared_row():
    shared = FakeControlPlane()
    hc.kv_put_sync("scope", "k", {"v": 1}, ttl_s=30, client=shared)
    assert shared.tables["hosted_coordination_kv"][0]["value"] == {"v": 1}
    assert asyncio.run(hc.kv_consume("scope", "k", client=shared)) == {"v": 1}


def test_lock_acquire_retries_once_with_same_owner_after_lost_response():
    shared = FakeControlPlane()
    real_rpc_value = shared.rpc_value
    calls = {"n": 0}

    def flaky(fn, body=None):
        if fn == "hosted_lock_acquire" and calls["n"] == 0:
            calls["n"] += 1
            # Model a committed acquire whose response never arrived.
            real_rpc_value(fn, body)
            raise RuntimeError("lost response")
        return real_rpc_value(fn, body)

    shared.rpc_value = flaky
    lock = hc.SharedLock("retry-key", ttl_s=30, wait_s=0, client=shared)

    async def run():
        await lock.acquire()
        assert lock.locked is True
        await lock.release()
        assert shared.tables["hosted_coordination_locks"] == []

    asyncio.run(run())


def test_lock_renew_extends_a_held_lease_and_rejects_a_foreign_owner():
    shared = FakeControlPlane()
    lock = hc.SharedLock("renew-key", ttl_s=30, wait_s=0, client=shared)

    async def run():
        await lock.acquire()
        row = shared.tables["hosted_coordination_locks"][0]
        before = row["expires_at"]
        owner = lock._owner
        # Live renewal by the owner extends expires_at.
        assert hc._renew_sync("renew-key", owner, 60, shared) is True
        assert (shared.tables["hosted_coordination_locks"][0]["expires_at"]
                > before)
        # A foreign owner cannot renew.
        assert hc._renew_sync(
            "renew-key", "other-host:1:zzz", 60, shared) is False
        # An expired lease cannot be renewed either.
        row["expires_at"] = _past()
        assert hc._renew_sync("renew-key", owner, 30, shared) is False
        await lock.release()

    asyncio.run(run())


def test_daemon_lease_renews_for_same_process_and_excludes_other_owner():
    shared = FakeControlPlane()

    async def run():
        first = await hc.try_daemon_lease("daemon_step:x", ttl_s=30,
                                          client=shared)
        again = await hc.try_daemon_lease("daemon_step:x", ttl_s=30,
                                           client=shared)
        renewed = await hc.renew_daemon_lease("daemon_step:x", ttl_s=30,
                                              client=shared)
        return first, again, renewed

    assert asyncio.run(run()) == (True, True, True)
    row = shared.tables["hosted_coordination_locks"][0]
    # A different machine (owner) is excluded while the lease is live.
    assert hc._acquire_with_retry("daemon_step:x", "other-host:1:abc",
                                  30, shared) is False
    # After expiry another owner can take over.
    row["expires_at"] = _past()
    assert hc._acquire_with_retry("daemon_step:x", "other-host:1:abc",
                                  30, shared) is True


def test_guarded_step_runs_anyway_when_coordination_store_is_down(monkeypatch):
    import tortoise.hosted_api as ha

    _armed(monkeypatch, ErrorControlPlane())
    ran: list[str] = []

    async def step():
        ran.append("ran")

    asyncio.run(ha._guarded_step("sweep under outage", step, lease_ttl_s=30))
    assert ran == ["ran"], (
        "availability wins over dedup during a coordination-store outage")


def test_mcp_github_connect_uses_the_shared_csrf_store(monkeypatch):
    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    monkeypatch.setattr(ha, "_GITHUB_STATES", {})
    from tortoise.mcp_server import tortoise_onboarding_github_connect

    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setattr("tortoise.mcp_server._current_org_id", _OrgCtx("org-1"))
    monkeypatch.setattr("tortoise.mcp_server._reject_graph_bound_mcp_org_surface",
                        lambda *_a, **_k: None)
    result = tortoise_onboarding_github_connect(org="acme")
    state = result["state"]
    # The state lives in the shared store, not this process's dict.
    assert state not in ha._GITHUB_STATES
    row = shared.tables["hosted_coordination_kv"][0]
    assert row["scope"] == "hosted:github_oauth_state"


class _OrgCtx:
    def __init__(self, value):
        self._value = value

    def get(self):
        return self._value

    def set(self, *_a, **_k):
        pass


def test_coordination_unavailable_maps_to_503(monkeypatch):
    import tortoise.hosted_api as ha

    resp = asyncio.run(ha._coordination_unavailable_handler(
        None, hc.CoordinationUnavailable("down")))
    assert resp.status_code == 503
    assert "Retry-After" in resp.headers


def test_watcher_thread_polls_when_gate_returns_true():
    from tortoise.backup_watcher import WatcherThread

    polled: list[int] = []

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

    thread = WatcherThread(_Watcher(), interval_seconds=1,
                           poll_gate=lambda: True)
    thread._stop = _Stop()
    thread._loop()
    assert polled, "the leader's gate must let the watcher poll"


def test_guarded_step_dedups_same_process_same_lease_key():
    import tortoise.hosted_api as ha

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def step():
            calls.append("enter")
            entered.set()
            await release.wait()
            calls.append("exit")

        first = asyncio.create_task(
            ha._guarded_step("same-key", step, lease_ttl_s=60))
        await entered.wait()
        # A second concurrent pass on the SAME process/key must skip.
        await ha._guarded_step("same-key", step, lease_ttl_s=60)
        release.set()
        await first
        return calls

    assert asyncio.run(run()) == ["enter", "exit"]


def test_boot_sweeps_use_the_periodic_lease_keys(monkeypatch):
    import tortoise.hosted_api as ha
    from tortoise import supabase_control as sc

    shared = FakeControlPlane()
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: shared)
    monkeypatch.setattr(ha, "_coordination", hc)

    async def _inline(fn, *, name, timeout=None):
        return fn()

    monkeypatch.setattr(ha, "run_on_daemon_worker", _inline)
    for attr in ("_sweep_events", "_purge_deleted_orgs",
                 "_purge_deleted_accounts", "_sweep_oauth_retention",
                 "_sweep_invite_ghosts", "_sweep_expired_invitations",
                 "_reconcile_metering_periods", "_sweep_telemetry_streams"):
        monkeypatch.setattr(ha, attr, lambda *_a, **_k: None)

    asyncio.run(ha._run_boot_sweeps())
    keys = {row["lock_key"] for row in shared.tables["hosted_coordination_locks"]}
    expected = {
        "daemon_step:event retention sweep",
        "daemon_step:deleted-team purge",
        "daemon_step:deleted-account purge",
        "daemon_step:oauth retention",
        "daemon_step:invite ghost sweep",
        "daemon_step:expired invitation sweep",
        "daemon_step:metering period reconciliation",
        "daemon_step:telemetry stream sweep",
    }
    assert expected <= keys, (
        f"boot sweeps must contend on the periodic lease keys; got {keys}")


def test_mcp_async_workspace_source_maps_coordination_unavailable(monkeypatch):
    from tortoise import mcp_v2

    def _down(*_a, **_k):
        raise hc.CoordinationUnavailable("down")

    monkeypatch.setattr(mcp_v2, "configure_workspace_source", _down)
    monkeypatch.setattr(mcp_v2, "_transport_gate", lambda: None)
    out = asyncio.run(mcp_v2._configure_workspace_source_async(
        source="github", action="connect"))
    assert out["code"] == "control_plane_unavailable"


def test_mcp_sync_error_mapping_uses_control_plane_unavailable():
    from tortoise import mcp_v2

    out = mcp_v2._exc_err(hc.CoordinationUnavailable("down"))
    assert out["code"] == "control_plane_unavailable"


def test_shared_lock_same_instance_times_out_instead_of_deadlocking():
    shared = FakeControlPlane()
    lock = hc.SharedLock("same-instance", ttl_s=30, wait_s=0.05,
                         poll_s=0.01, client=shared)

    async def run():
        await lock.acquire()
        with pytest.raises(hc.CoordinationUnavailable):
            await lock.acquire(timeout=0.05)
        await lock.release()

    asyncio.run(run())


def test_lost_lease_interrupts_holder_before_next_write():
    shared = FakeControlPlane()
    writes = []

    async def run():
        lock = hc.SharedLock("invite_org:test", ttl_s=1, client=shared)
        async with lock:
            shared.tables["hosted_coordination_locks"][0]["expires_at"] = _past()
            assert await hc.try_lease(lock.key, ttl_s=60, client=shared)
            await asyncio.wait_for(asyncio.shield(lock._renew_task), 3)
            writes.append("stale")

    with pytest.raises(hc.CoordinationUnavailable):
        asyncio.run(run())
    assert not writes


def test_lost_daemon_lease_stops_running_step(monkeypatch):
    import tortoise.hosted_api as ha

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    lost = asyncio.Event()
    writes = []

    async def renew(*args, **kwargs):
        lost.set()
        return False

    async def step():
        await asyncio.wait_for(lost.wait(), 3)
        writes.append("stale")

    monkeypatch.setattr(hc, "renew_daemon_lease", renew)
    asyncio.run(ha._guarded_step("loss", step, lease_ttl_s=1))
    assert lost.is_set()
    assert writes == []


@pytest.mark.parametrize("cancel", [False, True])
def test_invite_lease_outlives_abandoned_worker(monkeypatch, cancel):
    import threading

    import tortoise.hosted_api as ha
    from tortoise import monitoring, supabase_control

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    finish = threading.Event()
    started = asyncio.Event()
    abandoned = asyncio.Event()

    async def run():
        loop = asyncio.get_running_loop()

        def accept(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert finish.wait(5)
            return {"org_id": "org"}

        def record(*args, **kwargs):
            loop.call_soon_threadsafe(abandoned.set)

        async def allow(*args):
            pass

        monkeypatch.setattr(ha, "_check_invite_accept_rate_limit", allow)
        monkeypatch.setattr(ha, "_onboarding_v2", lambda r: False)
        monkeypatch.setattr(supabase_control, "invitation_accept", accept)
        monkeypatch.setattr(monitoring, "CONTROL_PLANE_OFFLOAD_TIMEOUT_S", 0.2)
        monkeypatch.setattr(monitoring, "record_control_plane_offload", record)
        task = asyncio.create_task(ha.accept_invite(
            {"token": "test"}, None, {"user_id": "alice"}))
        try:
            await asyncio.wait_for(started.wait(), 3)
            if cancel:
                task.cancel()
            await asyncio.wait_for(abandoned.wait(), 3)
            contender = ha._org_create_lock("alice")
            with pytest.raises(hc.CoordinationUnavailable):
                await contender.acquire(timeout=0.1)
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError if cancel else ha.HTTPException):
                await task
        async with ha._org_create_lock("alice"):
            assert finish.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("rpc", [False, True])
def test_worker_sends_acquired_fence_and_aborts_on_database_refusal(rpc):
    import json

    import httpx

    from tortoise import monitoring, supabase_control

    shared = FakeControlPlane()
    client = supabase_control.SupabaseControlPlane("https://example.invalid", "test")
    observed = []

    def refuse(request):
        observed.append(json.loads(request.headers["x-hosted-lease"]))
        return httpx.Response(503, json={"code": "PT503"})

    def write():
        if rpc:
            client.rpc("provision_team")
        else:
            client.query("invitations", method="PATCH")

    async def run():
        with pytest.raises(hc.CoordinationUnavailable):
            async with hc.SharedLock("org_create:test", client=shared):
                row = shared.tables["hosted_coordination_locks"][0]
                expected = [row["lock_key"], row["owner"]]
                with pytest.raises(hc.CoordinationUnavailable):
                    await monitoring.run_control_plane_call(write, op="test")
                # Even a caller that handles the first failure cannot send
                # another mutation under the rejected token.
                with pytest.raises(hc.CoordinationUnavailable):
                    await monitoring.run_control_plane_call(write, op="test")
        assert observed == [expected]

    client._http.close()
    with httpx.Client(transport=httpx.MockTransport(refuse)) as client._http:
        asyncio.run(run())


def test_daemon_worker_cannot_start_second_purge_after_loss(monkeypatch):
    import threading
    from types import SimpleNamespace

    import tortoise.event_store as events
    import tortoise.hosted_api as ha

    _armed(monkeypatch, FakeControlPlane())
    entered = threading.Event()
    resume = threading.Event()
    finished = threading.Event()
    effects = []

    def purge(*args, **kwargs):
        effects.append("first")
        entered.set()
        assert resume.wait(5)

    async def renew(*args, **kwargs):
        assert entered.is_set()
        return False

    def sweep():
        try:
            ha._sweep_events()
        finally:
            finished.set()

    async def step():
        await ha.run_on_daemon_worker(sweep, name="test-lease-loss")

    monkeypatch.setattr(ha, "_iter_registered_orgs", lambda: [{"org_id": "test"}])
    sdk = SimpleNamespace(_get_proj=lambda: None)
    monkeypatch.setattr(ha, "_org_sdk", lambda *a, **kw: sdk)
    monkeypatch.setattr(events, "purge_expired", purge)
    monkeypatch.setattr(events, "purge_overflow", lambda *a, **kw: effects.append("second"))
    monkeypatch.setattr(hc, "renew_daemon_lease", renew)
    try:
        asyncio.run(ha._guarded_step("purge", step, lease_ttl_s=1))
    finally:
        resume.set()
    assert finished.wait(3)
    assert effects == ["first"]


@pytest.mark.parametrize("cancel", [False, True])
def test_exit_bounds_worker_drain_and_defers_release(monkeypatch, cancel):
    from concurrent.futures import Future

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)
    monkeypatch.setattr(hc, "_LOCK_DRAIN_TIMEOUT_S", 0.02)

    async def run():
        lock = hc.SharedLock("org_create:test", client=shared)
        worker = Future()
        entered = asyncio.Event()

        async def request():
            async with lock:
                lock._lease.pending.append(worker)
                entered.set()
                if cancel:
                    await asyncio.Future()
                await asyncio.sleep(0)

        task = asyncio.create_task(request())
        await entered.wait()
        renewal = lock._renew_task
        if cancel:
            task.cancel()
        try:
            done, _ = await asyncio.wait({task}, timeout=0.5)
            assert done == {task}
            assert renewal.cancelled()
            if cancel:
                assert task.cancelled()
            else:
                with pytest.raises(hc.CoordinationUnavailable):
                    task.result()
            assert shared.tables["hosted_coordination_locks"]
        finally:
            worker.set_result(None)
            await asyncio.gather(task, return_exceptions=True)
        async with hc.SharedLock("org_create:test", client=shared, wait_s=1):
            pass

    asyncio.run(run())


def test_exit_releases_after_worker_settles_inside_grace(monkeypatch):
    from concurrent.futures import Future

    shared = FakeControlPlane()
    _armed(monkeypatch, shared)

    async def run():
        lock = hc.SharedLock("org_create:test", client=shared)
        worker = Future()
        async with lock:
            lock._lease.pending.append(worker)
            asyncio.get_running_loop().call_soon(worker.set_result, None)
        assert worker.done()
        assert shared.tables["hosted_coordination_locks"] == []

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["http", "graph"])
def test_webhook_blocks_side_effects_after_lease_loss(monkeypatch, boundary):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import httpx

    from tortoise import webhook_delivery as webhook

    lease = hc.Lease("webhook", "owner", float("inf"))
    post = Mock(return_value=SimpleNamespace(status_code=200))
    query = Mock()

    def resolve(*args, **kwargs):
        lease.lost.set()
        return [("https://192.0.2.1/", "example.org", "example.org")]

    monkeypatch.setattr(webhook, "_pinned_targets", resolve)
    monkeypatch.setattr(httpx.Client, "post", post)
    token = hc._current.set(lease)
    try:
        with pytest.raises(hc.CoordinationUnavailable, match="lease lost"):
            if boundary == "http":
                webhook.WebhookTransport().post("https://example.org/", b"", {})
            else:
                lease.lost.set()
                webhook._run(SimpleNamespace(g=SimpleNamespace(query=query)),
                             "CREATE (:WebhookDelivery)")
    finally:
        hc._current.reset(token)
    post.assert_not_called()
    query.assert_not_called()


@pytest.mark.parametrize("hosted", [False, True])
def test_telemetry_sweep_propagates_lease_loss(monkeypatch, hosted):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tortoise import hosted_api, monitoring

    lease = hc.Lease("telemetry", "owner", float("inf"))
    monkeypatch.setattr(monitoring, "_TELEMETRY_CMD_NOPERM", set())

    def scan(cmd, *args):
        assert cmd == "SCAN"
        lease.lost.set()
        return 0, ["telemetry{test}"]

    client = SimpleNamespace(execute_command=Mock(side_effect=scan))
    close = Mock()
    sdk = SimpleNamespace(
        _get_proj=lambda: SimpleNamespace(db=SimpleNamespace(connection=client)),
        close=close,
    )
    monkeypatch.setattr(hosted_api, "_make_sdk", lambda **kwargs: sdk)
    token = hc._current.set(lease)
    try:
        with pytest.raises(hc.CoordinationUnavailable, match="lease lost"):
            if hosted:
                hosted_api._sweep_telemetry_streams()
            else:
                monitoring.trim_telemetry_streams(client)
    finally:
        hc._current.reset(token)
    client.execute_command.assert_called_once()
    if hosted:
        close.assert_called_once()


def test_coordination_migration_times_out_behind_active_writer():
    import os
    from pathlib import Path

    dsn = os.environ.get("TEST_RECORD_DB_URI")
    if not dsn:
        pytest.skip("requires a disposable PostgreSQL coordination schema")
    psycopg2 = pytest.importorskip("psycopg2")
    migration = (
        Path(__file__).resolve().parents[1] / "supabase" / "migrations"
        / "20261231240000_hosted_coordination.sql"
    ).read_text()
    with psycopg2.connect(dsn) as writer, writer.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.hosted_coordination_locks')")
        if cursor.fetchone()[0] is None:
            pytest.skip("coordination migration has not been applied to the test database")
        cursor.execute("DELETE FROM public.organizations WHERE false")
        with psycopg2.connect(dsn) as ddl, ddl.cursor() as migration_cursor:
            migration_cursor.execute("SET statement_timeout = '5s'")
            with pytest.raises(psycopg2.errors.LockNotAvailable, match="lock timeout"):
                migration_cursor.execute(migration)
            ddl.rollback()
