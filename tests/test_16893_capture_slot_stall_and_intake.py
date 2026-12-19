"""#16893 — capture slot stall watchdog (pre-submit + queued eviction) and bounded intake trickle.

Live production evidence (2026-12-19): `capture.in_flight` sat permanently at
`16/16` (`workers=4`) with `record_last_write_at` frozen 25+ minutes while
`capture.intake` showed `accepted=367, completed=0, deferred=153->155` under
sustained `cpu-steal` (~76%).

Three behaviours are pinned here:
1. A deferred capture task handed off via `slot.hand_off()` that stalls BEFORE
   `_run_capture_bounded` (e.g. `build_master_list` queued behind parked
   `_CAPTURE_EXECUTOR` workers) is cancelled at the worker deadline and
   releases both `_CAPTURE_IN_FLIGHT` and its `_CAPTURE_SESSIONS` key.
2. A queued-but-unstarted future inside `_run_capture_bounded` is evicted via
   `cfut.cancel()` when its worker deadline elapses (never running later), and
   concurrent `slot.worker_done()` calls decrement `_CAPTURE_IN_FLIGHT` once.
3. Under sustained host overload (`cpu-steal`), `#16514` backpressure still
   defers immediately and whenever capture slots are busy, while allowing a
   bounded 1-item trickle per interval once slots are healthy so intake cannot
   starve permanently at `completed=0`.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time

import pytest

from tortoise import capture_intake as ci
from tortoise import hosted_api as ha


def _org() -> dict:
    return {"org_id": "org_16893", "team_id": "team_16893"}


def _body(i: int) -> ha.SessionRequest:
    return ha.SessionRequest(
        session_id=f"s16893_{i}",
        harness="pi",
        conversation=[{"role": "user", "content": f"turn {i}"}],
    )


def test_pre_submit_queued_capture_task_releases_slot_and_session_key_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    """A handed-off capture task stuck BEFORE `_run_capture_bounded` (e.g.
    `build_master_list` queued behind parked workers) must not peg
    `_CAPTURE_IN_FLIGHT` or `_CAPTURE_SESSIONS` past the worker deadline."""
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 16)
    session_key = "org_16893:graph_a:sess_pre_submit"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        assert session_key in ha._CAPTURE_SESSIONS

        loop = asyncio.get_running_loop()
        state: dict = {"attempted": False, "finalized": False}
        attempt = ha._CaptureAttempt(loop, slot, None, "sess_pre_submit", state)

        # Simulate the deferred REST lane: hand off slot, start extraction task
        # blocked BEFORE `_run_capture_bounded`, then ACK and release request side.
        slot.hand_off()
        slot.tail_pending()
        never = loop.create_future()

        async def _stalled_pre_submit():
            await never

        task = asyncio.create_task(_stalled_pre_submit())
        attempt.bind_task(task, role="extraction")
        ha._arm_capture_slot_deadline(slot, task)
        attempt.mark_handed_off()
        slot.release()

        # Still held immediately after ACK.
        assert ha._capture_in_flight_count() == baseline + 1
        assert session_key in ha._CAPTURE_SESSIONS

        # Wait past the 0.05s deadline: watchdog cancels task, decrements slot,
        # and attempt finalizer completes tail to free the session key.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS
                    and task.done()):
                break
            await asyncio.sleep(0.01)

        assert task.cancelled(), "stalled pre-submit task was not cancelled"
        assert ha._capture_in_flight_count() == baseline, (
            "pre-submit stall permanently pegged _CAPTURE_IN_FLIGHT")
        assert session_key not in ha._CAPTURE_SESSIONS, (
            "pre-submit stall permanently pinned _CAPTURE_SESSIONS")

    asyncio.run(_run())


def test_queued_extraction_future_evicted_on_worker_deadline_and_single_decrement(
    monkeypatch: pytest.MonkeyPatch,
):
    """A queued future inside `_run_capture_bounded` is cancelled on deadline
    so it never runs later, and racing `worker_done()` calls decrement once."""
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 16)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", pool)
    baseline = ha._capture_in_flight_count()

    gate = threading.Event()
    started = threading.Event()
    queued_ran = threading.Event()

    def _blocker():
        started.set()
        gate.wait(timeout=5.0)

    def _queued_work():
        queued_ran.set()
        return "should-never-run"

    try:
        blocker_fut = pool.submit(_blocker)
        assert started.wait(timeout=2.0)

        async def _run() -> None:
            slot = ha._reserve_capture_slot(None)
            assert ha._capture_in_flight_count() == baseline + 1
            with pytest.raises(asyncio.CancelledError):
                await ha._run_capture_bounded(slot, _queued_work)
            # Racing duplicate worker_done() calls must be strictly idempotent.
            slot.worker_done()
            slot.worker_done()
            assert ha._capture_in_flight_count() == baseline

        asyncio.run(_run())
    finally:
        gate.set()
        blocker_fut.result(timeout=5.0)
        pool.shutdown(wait=True)

    assert not queued_ran.is_set(), (
        "expired queued future was not cancelled and ran after slot release")
    assert ha._capture_in_flight_count() == baseline


def test_sustained_host_overload_allows_bounded_trickle_without_bursting(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    """#16893 + #16514: sustained `cpu-steal` still defers immediately and
    whenever capture slots are busy, but once slots are healthy and the trickle
    interval elapses it drains at most 1 item per window (never a burst)."""
    store = ci.MemoryIntakeStore()
    counters = ci.IntakeCounters()
    staging = (tmp_path / "staging").resolve()
    staging.mkdir(parents=True, exist_ok=True)
    fake_now = {"t": 1000.0}

    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_LAST_DRAIN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(staging))
    monkeypatch.setattr(ha, "_capture_intake_for_proj",
                        lambda _proj: ha._CaptureIntakeQueue(
                            store=store, counters=counters,
                            stage_root=lambda: str(staging)))
    monkeypatch.setattr(ha, "_capture_intake_store_for_proj", lambda _proj: store)
    monkeypatch.setattr(ha, "_capture_intake_open_sdk", lambda _org: _DummySDK())
    monkeypatch.setattr(ha, "_data_sdk", lambda _org: _DummySDK())
    monkeypatch.setattr(ha, "_data_graph_name", lambda _org: None)
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "1")
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_HOST_BACKPRESSURE", "1")
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_OVERLOAD_TRICKLE_S", "60")
    monkeypatch.setattr(ha.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal"]})

    async def _direct_offload(fn, *, op=""):
        return fn()

    monkeypatch.setattr(ha, "_graph_offload", _direct_offload)

    # Queue 3 items directly into the intake queue.
    q = ha._CaptureIntakeQueue(store=store, counters=counters,
                               stage_root=lambda: str(staging))
    for i in range(3):
        q.accept(org_id="org_16893", graph=None, session_id=f"s16893_{i}",
                 payload=_body(i).model_dump(mode="json"))
    assert len(store.rows(state="queued")) == 3

    drained_ids: list[str] = []

    async def _ok_capture(body, request, org, slot=None, state=None,
                          deferred_resume=False, gate_only=False,
                          ingest_charged=False):
        drained_ids.append(body.session_id)
        return {"status": "ok", "errors": []}

    monkeypatch.setattr(ha, "_capture_session_impl", _ok_capture)
    key = "org_16893:None"

    # 1. Immediate call under cpu-steal: defers (#16514 preserved).
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert drained_ids == []
    assert counters.deferred == 1

    # 2. Even after trickle interval elapses, busy slots still defer (#16514).
    fake_now["t"] += 120.0
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 4)
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert drained_ids == []
    assert counters.deferred == 2

    # 3. Healthy slots + elapsed trickle interval: drains EXACTLY 1 item (no burst).
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert len(drained_ids) == 1
    assert counters.completed == 1
    assert len(store.rows(state="queued")) == 2

    # 4. Immediate retry within new trickle window: defers again.
    fake_now["t"] += 10.0
    asyncio.run(ha._capture_intake_drain(_org(), None, key))
    assert len(drained_ids) == 1
    assert counters.deferred == 3

    # 5. Sweep under sustained cpu-steal kicks 1 trickle once window elapses.
    kicked: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        ha, "_capture_intake_kick",
        lambda org, graph, *, trickle=False: kicked.append(
            (f"{org['org_id']}:{graph}", trickle)))

    async def _no_enrol():
        return 0

    monkeypatch.setattr(ha, "_capture_intake_enrol", _no_enrol)
    ha._capture_intake_note_tenant(_org(), None)
    fake_now["t"] += 60.0

    calls = {"n": 0}

    async def _sleep_once(_interval):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        raise asyncio.CancelledError()

    monkeypatch.setattr(ha.asyncio, "sleep", _sleep_once)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ha._capture_intake_sweep(60.0))
    assert kicked == [(key, True)]


def test_trickle_zero_disables_direct_trickle_kick(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16893 review P1: `TRICKLE_S=0` disables trickle even for direct
    `trickle=True` drains (the sweep is not the only caller)."""
    counters = ci.IntakeCounters()
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_OVERLOAD_TRICKLE_S", "0")
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal"]})
    claims: list[int] = []
    monkeypatch.setattr(ha, "_capture_intake_claim_sync",
                        lambda org: (claims.append(1), None)[1])

    asyncio.run(ha._capture_intake_drain(
        _org(), None, "org_16893:None", trickle=True))

    assert claims == []
    assert counters.deferred == 1
    assert ha._CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE is False


def test_concurrent_overdue_trickles_admit_at_most_one_tenant(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    """#16893 review P1: two concurrent overdue tenants kicked at once under
    overload let at most ONE enter trickle; the second defers."""
    store = ci.MemoryIntakeStore()
    counters = ci.IntakeCounters()
    staging = (tmp_path / "staging").resolve()
    staging.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TENANTS", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_DRAINERS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TASKS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_LAST_DRAIN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_GENERATION", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE",
                        {"org_a:None": 800.0, "org_b:None": 800.0})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    monkeypatch.setattr(ha, "_CAPTURE_SESSIONS", {})
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(staging))
    monkeypatch.setattr(
        ha, "_capture_intake_for_proj",
        lambda _proj: ha._CaptureIntakeQueue(
            store=store, counters=counters,
            stage_root=lambda: str(staging)))
    monkeypatch.setattr(ha, "_capture_intake_open_sdk", lambda _org: _DummySDK())
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE", "1")
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_HOST_BACKPRESSURE", "1")
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_OVERLOAD_TRICKLE_S", "60")
    monkeypatch.setattr(ha.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal"]})

    q = ha._CaptureIntakeQueue(store=store, counters=counters,
                               stage_root=lambda: str(staging))
    for idx, org_id in enumerate(("org_a", "org_b")):
        q.accept(org_id=org_id, graph=None,
                 session_id=f"{org_id}_session",
                 payload=_body(idx).model_dump(mode="json"))
    assert len(store.rows(state="queued")) == 2

    processed: list[str] = []

    async def _ok_capture(body, request, org, slot=None, state=None,
                          deferred_resume=False, gate_only=False,
                          ingest_charged=False):
        processed.append(body.session_id)
        return {"status": "ok", "errors": []}

    monkeypatch.setattr(ha, "_capture_session_impl", _ok_capture)

    async def _run() -> None:
        first_blocked = asyncio.Event()
        release = asyncio.Event()

        async def _offload(fn, *, op=""):
            if op == "capture_intake.reclaim":
                args = getattr(fn, "args", ())
                org = args[0] if args else None
                if (isinstance(org, dict) and org.get("org_id") == "org_a"
                        and not first_blocked.is_set()):
                    first_blocked.set()
                    await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_graph_offload", _offload)

        ha._capture_intake_kick(
            {"org_id": "org_a", "team_id": "t_a"}, None, trickle=True)
        ha._capture_intake_kick(
            {"org_id": "org_b", "team_id": "t_b"}, None, trickle=True)

        await asyncio.wait_for(first_blocked.wait(), timeout=2.0)
        for _ in range(50):
            if counters.deferred:
                break
            await asyncio.sleep(0)
        assert counters.deferred == 1, (
            "the second concurrent tenant was not deferred")
        assert ha._CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE is True
        assert set(ha._CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE) == {"org_a:None"}

        release.set()
        tasks = list(ha._CAPTURE_INTAKE_TASKS)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(_run())
    assert ha._CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE is False
    assert processed == ["s16893_0"]


class _DummySDK:
    def _get_proj(self):
        return object()

    def close(self):
        return None
