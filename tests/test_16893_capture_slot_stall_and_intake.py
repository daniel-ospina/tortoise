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
            # #16893 review P1: a deadline eviction of a QUEUED future is a
            # TimeoutError, never an unhandled CancelledError.
            with pytest.raises(TimeoutError):
                await ha._run_capture_bounded(slot, _queued_work)
            # Duplicate worker_done() calls must be strictly idempotent (the
            # lock guard is the concurrency invariant).
            slot.worker_done()
            slot.worker_done()
            assert ha._capture_in_flight_count() == baseline

            # A REAL external cancellation must still propagate CancelledError
            # (the endpoint's request-gone arm and lifespan shutdown read it).
            # Open the deadline so the cancel below is never raced by eviction.
            monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "30")
            slot2 = ha._reserve_capture_slot(None)
            assert ha._capture_in_flight_count() == baseline + 1
            task = asyncio.create_task(
                ha._run_capture_bounded(slot2, _queued_work))
            await asyncio.sleep(0.005)  # still queued, deadline not elapsed
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            deadline = time.monotonic() + 2.0
            while (time.monotonic() < deadline
                   and ha._capture_in_flight_count() != baseline):
                await asyncio.sleep(0.01)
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
    fake_now = {"t": 1000.0}
    monkeypatch.setattr(ha.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(ha._monitoring, "capacity_snapshot",
                        lambda: {"reasons": ["cpu-steal"]})

    q = ha._CaptureIntakeQueue(store=store, counters=counters,
                               stage_root=lambda: str(staging))
    # Deterministic FIFO ids: `item_id_for` appends a random 12-hex suffix, so
    # two accepts in the same millisecond sort arbitrarily and the SHARED
    # `MemoryIntakeStore` would hand the admitted tenant whichever row sorted
    # first — a coin flip on which payload the test sees (found by the VGATE
    # verifier: ~50% when both accepts share a ms).
    _item_ids = iter(range(1, 100))
    monkeypatch.setattr(
        ci, "item_id_for",
        lambda now=None: f"ci_{next(_item_ids):013d}_000000000000")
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
        for _ in range(1000):
            if first_blocked.is_set():
                break
            await asyncio.sleep(0)
        assert first_blocked.is_set(), "org_a never entered the trickle path"
        # Advance past the global trickle interval so ONLY the process-wide
        # ACTIVE guard can refuse org_b (mutating that guard must redden).
        fake_now["t"] += 120.0
        ha._capture_intake_kick(
            {"org_id": "org_b", "team_id": "t_b"}, None, trickle=True)
        for _ in range(1000):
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


# ── #16893 review P2: stalled `build_master_list` inside the REAL impl ────


def _install_pre_vocab_stubs(monkeypatch: pytest.MonkeyPatch):
    """Stub the capture gates + record phase so the REAL `_capture_session_impl`
    reaches the v2 tenant-vocabulary compile (`build_master_list`) without a
    graph. The compile itself is what the tests park and time out."""
    from tortoise import cohort_cost as cohort_mod
    from tortoise import quota as quota_mod

    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 16)
    monkeypatch.delenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", raising=False)
    monkeypatch.delenv("TORTOISE_SESSION_EXTRACTOR", raising=False)
    # Make sure the v2 lane is chosen and extraction is enabled.
    monkeypatch.setattr(ha, "_capture_extract_enabled", lambda _org, _st: True)

    async def _recording_ok(_org):
        return (True, None, {})

    monkeypatch.setattr(ha, "_session_recording_allowed_off_loop",
                        _recording_ok)
    monkeypatch.setattr(ha, "_llm_provider_available", lambda: True)

    class _FakeSDK:
        _journal_write_failures = 0
        _record_tenant = None

        def _get_event_log(self):
            return None

        def _create_event(self, *_a, **_k):
            return {"id": "ev_16893"}

        def _materialize_session_source(self, *_a, **_k):
            return None

    class _FakeProj:
        required_embedding_dim = 8

    fake_sdk = _FakeSDK()
    fake_proj = _FakeProj()

    async def _probe(_org, _sid):
        # fresh session: (exists, capture_ok, extractor, harness, diagnostics)
        return (fake_sdk, fake_proj, (None, None, None, None, None))

    monkeypatch.setattr(ha, "_capture_session_probe_off_loop", _probe)

    async def _direct_offload(fn, *, op="", timeout=None):
        return fn()

    monkeypatch.setattr(ha, "_graph_offload", _direct_offload)
    monkeypatch.setattr(quota_mod, "count_org_usage", lambda *_a, **_k: 0)

    class _Admission:
        allowed = True

    monkeypatch.setattr(quota_mod, "commit_ingest_admit",
                        lambda *_a, **_k: _Admission())
    monkeypatch.setattr(cohort_mod, "enforce_cohort_cost_cap",
                        lambda _org: None)

    async def _limits_ok(*_a, **_k):
        return None

    monkeypatch.setattr(ha, "_check_capture_limits_off_loop", _limits_ok)
    # Record-phase writes and phase bookkeeping are not under test here.
    monkeypatch.setattr(
        ha, "_write_session_and_turns",
        lambda *_a, **_k: {"turn_texts": [], "redacted_total": 0})
    monkeypatch.setattr(ha, "_write_capture_phase", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_clear_capture_phase", lambda *_a, **_k: None)
    monkeypatch.setattr(ha, "_capture_abandoned_marker", lambda *_a, **_k: None)
    return fake_sdk, fake_proj


def _park_capture_executor(monkeypatch: pytest.MonkeyPatch):
    """A 1-worker `_CAPTURE_VOCAB_EXECUTOR` whose only worker is parked on an
    Event, so `build_master_list` (submitted there) is QUEUED and never runs."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(ha, "_CAPTURE_VOCAB_EXECUTOR", pool)
    gate = threading.Event()
    started = threading.Event()

    def _blocker():
        started.set()
        gate.wait(timeout=10.0)

    blocker = pool.submit(_blocker)
    assert started.wait(timeout=2.0)
    return pool, gate, blocker


def _release_parked(pool, gate, blocker) -> None:
    gate.set()
    blocker.result(timeout=5.0)
    pool.shutdown(wait=True)


def _org_16893() -> dict:
    return {"org_id": "org_16893", "team_id": "team_16893",
            "tier": "free", "max_points": 1_000_000}


def test_stalled_vocab_compile_inline_capture_raises_timeout_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16893 review P2: a stalled `build_master_list` inside the inline
    `_capture_session_impl` lane (`request is None`, the MCP path) surfaces as
    `TimeoutError` (never `CancelledError`) and leaves no pinned slot or session
    key behind."""
    _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setattr(ha, "_CAPTURE_VOCAB_TIMEOUT_S", 0.05)
    session_key = "org_16893:inline:sess_vocab_stall"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()
    pool, gate, blocker = _park_capture_executor(monkeypatch)

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            with pytest.raises(TimeoutError):
                await ha._capture_session_impl(
                    _body(1), None, _org_16893(), slot=slot, state={})
        finally:
            # The MCP tool's own teardown releases the request side.
            slot.release()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS):
                break
            await asyncio.sleep(0.01)
        assert ha._capture_in_flight_count() == baseline, (
            "stalled vocab compile pinned the capture slot")
        assert session_key not in ha._CAPTURE_SESSIONS, (
            "stalled vocab compile pinned the session key")

    try:
        asyncio.run(_run())
    finally:
        _release_parked(pool, gate, blocker)


def test_inline_capture_deadline_eviction_raises_timeout_not_cancelled(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16893 review P1 #1 (+ R2 review P2): on the inline (`request=None`, MCP)
    lane a deadline eviction of the QUEUED extraction future must surface as
    `TimeoutError` (never an unhandled `CancelledError`) and the deadline arm
    itself must release the slot capacity.

    Discrimination: pre-fix `_run_capture_bounded` raised `CancelledError` out of
    `asyncio.wrap_future(cfut)` here, so `pytest.raises(TimeoutError)` reds."""
    fake_sdk, _fake_proj = _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setattr(ha, "_CAPTURE_VOCAB_TIMEOUT_S", 30.0)
    # First call is the vocab-compile bound (no timeout here); the second is
    # `_run_capture_bounded`'s worker deadline, which evicts the queued future.
    _deadlines = iter([30.0, 0.05])
    monkeypatch.setattr(ha, "_capture_worker_deadline_s",
                        lambda: next(_deadlines, 0.05))
    session_key = "org_16893:inline:sess_extract_evict"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", pool)
    gate = threading.Event()
    blocker: dict = {}

    def _blocker():
        gate.wait(timeout=10.0)

    def _vocab_then_park(sdk=None):
        # Queue the blocker BEFORE returning: when this stub's worker becomes
        # free it picks the blocker up, so the extraction future
        # `_run_capture_bounded` submits next is QUEUED behind it, never run.
        blocker["fut"] = pool.submit(_blocker)
        return None

    monkeypatch.setattr(
        "tortoise.extractor_v2.build_master_list", _vocab_then_park)
    extracted: list = []

    def _extract_v2(*_a, **_k):
        extracted.append(1)
        return ([], {"errors": [], "warnings": [], "provider": None,
                     "route": None, "failover_used": False, "mode": "v2",
                     "stats": {}})

    monkeypatch.setattr(fake_sdk, "_extract_session_v2", _extract_v2,
                        raising=False)

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            with pytest.raises(TimeoutError):
                await ha._capture_session_impl(
                    _body(3), None, _org_16893(), slot=slot, state={})
            # Released by the DEADLINE arm's `worker_done`, before any caller
            # teardown: the caller's `slot.release()` runs in the finally below.
            assert ha._capture_in_flight_count() == baseline, (
                "deadline eviction did not release the capture slot")
        finally:
            slot.release()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if session_key not in ha._CAPTURE_SESSIONS:
                break
            await asyncio.sleep(0.01)
        assert session_key not in ha._CAPTURE_SESSIONS

    try:
        asyncio.run(_run())
    finally:
        gate.set()
        if blocker.get("fut") is not None:
            blocker["fut"].result(timeout=5.0)
        pool.shutdown(wait=True)
    assert not extracted, "the evicted queued extraction future ran"


def test_stalled_vocab_compile_deferred_capture_propagates_timeout(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16893 review P2 (P1 #2's arm): on the deferred REST lane the extraction
    task's own `TimeoutError` arrives INSIDE the `_grace` join. It must propagate
    instead of being read as the join's own expiry and turned into a false
    `accepted` HTTP 200."""
    _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setattr(ha, "_CAPTURE_VOCAB_TIMEOUT_S", 0.05)
    # A real grace window: the task raises its TimeoutError well inside it, and
    # the join is NOT what expired.
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 2.0)
    session_key = "org_16893:deferred:sess_vocab_stall"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()
    pool, gate, blocker = _park_capture_executor(monkeypatch)

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            with pytest.raises(TimeoutError):
                await ha._capture_session_impl(
                    _body(2), object(), _org_16893(), slot=slot, state={})
        finally:
            slot.release()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS):
                break
            await asyncio.sleep(0.01)
        assert ha._capture_in_flight_count() == baseline
        assert session_key not in ha._CAPTURE_SESSIONS

    try:
        asyncio.run(_run())
    finally:
        _release_parked(pool, gate, blocker)


def test_pre_submit_deadline_inside_grace_join_is_not_a_client_disconnect(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16899 R3 review P2: `_expire_pre_submit` cancels the extraction task when
    the pre-submit deadline elapses. While the request is still inside the
    `_grace` join, `asyncio.shield` surfaces that INNER cancellation as
    `CancelledError` — it must not be read as "the REQUEST went away" (that arm
    re-raises, the request task ends cancelled and NO response is sent). It
    surfaces as `TimeoutError`, like the other deadline arms."""
    _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 2.0)
    session_key = "org_16893:deferred:sess_pre_submit_grace"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()
    pool, gate, blocker = _park_capture_executor(monkeypatch)

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            with pytest.raises(TimeoutError):
                await ha._capture_session_impl(
                    _body(4), object(), _org_16893(), slot=slot, state={})
        finally:
            slot.release()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS):
                break
            await asyncio.sleep(0.01)
        assert ha._capture_in_flight_count() == baseline, (
            "pre-submit deadline inside the grace join pinned the capture slot")
        assert session_key not in ha._CAPTURE_SESSIONS, (
            "pre-submit deadline inside the grace join pinned the session key")

    try:
        asyncio.run(_run())
    finally:
        _release_parked(pool, gate, blocker)


def test_deferred_vocab_compile_timeout_after_ack_marks_abandoned_for_retry(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16899 review P1: a vocab-compile timeout AFTER the deferred ACK must
    write the abandoned marker (`capture_ok=false`) so a same-session re-POST
    takes the TRUE-retry lane instead of legacy-replaying with zero extraction."""
    _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setattr(ha, "_CAPTURE_VOCAB_TIMEOUT_S", 0.05)
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 0.01)
    markers: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ha, "_capture_abandoned_marker",
        lambda _proj, sid, lane: markers.append((sid, lane)))
    session_key = "org_16893:deferred:sess_vocab_timeout_after_ack"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()
    pool, gate, blocker = _park_capture_executor(monkeypatch)

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            ack = await ha._capture_session_impl(
                _body(5), object(), _org_16893(), slot=slot, state={})
        finally:
            slot.release()
        assert isinstance(ack, dict)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (markers and ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS):
                break
            await asyncio.sleep(0.01)
        assert markers == [("s16893_5", "v2")], (
            "post-ACK vocab timeout did not write the abandoned marker")
        assert ha._capture_in_flight_count() == baseline
        assert session_key not in ha._CAPTURE_SESSIONS

    try:
        asyncio.run(_run())
    finally:
        _release_parked(pool, gate, blocker)


def test_deferred_capture_blocked_in_pre_submit_status_write_hits_slot_deadline(
    monkeypatch: pytest.MonkeyPatch,
):
    """#16899 review P2: exercise the production `_arm_capture_slot_deadline`
    call site. The vocab compile returns fast, then the deferred task blocks in
    the pre-submit `extracting` status write — only the armed slot deadline can
    cancel it and release both the slot and the session key."""
    _install_pre_vocab_stubs(monkeypatch)
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.05")
    monkeypatch.setattr(ha, "_capture_ack_grace_s", lambda _request: 0.01)
    monkeypatch.setattr(
        "tortoise.extractor_v2.build_master_list", lambda sdk=None: None)

    blocked = asyncio.Event()
    real_mark = ha._mark_capture_extraction_phase

    async def _block_extracting(proj, session_id, phase, now, attempt=None):
        if phase == "extracting":
            blocked.set()
            await asyncio.Event().wait()
        return await real_mark(proj, session_id, phase, now, attempt=attempt)

    monkeypatch.setattr(ha, "_mark_capture_extraction_phase", _block_extracting)
    session_key = "org_16893:deferred:sess_pre_submit_write"
    ha._CAPTURE_SESSIONS.pop(session_key, None)
    baseline = ha._capture_in_flight_count()

    async def _run() -> None:
        slot = ha._reserve_capture_slot(session_key)
        state: dict = {}
        assert ha._capture_in_flight_count() == baseline + 1
        try:
            ack = await ha._capture_session_impl(
                _body(6), object(), _org_16893(), slot=slot, state=state)
        finally:
            slot.release()
        assert isinstance(ack, dict)
        attempt = state.get("attempt")
        assert attempt is not None
        task = attempt._extraction_task
        assert task is not None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (task.done() and ha._capture_in_flight_count() == baseline
                    and session_key not in ha._CAPTURE_SESSIONS):
                break
            await asyncio.sleep(0.01)
        assert blocked.is_set(), "task never reached the pre-submit status write"
        assert task.cancelled(), (
            "pre-submit status write was not cancelled by the slot deadline")
        assert ha._capture_in_flight_count() == baseline, (
            "pre-submit status write pinned the capture slot")
        assert session_key not in ha._CAPTURE_SESSIONS, (
            "pre-submit status write pinned the session key")

    asyncio.run(_run())


@pytest.fixture
def stalled_queue(monkeypatch, tmp_path):
    now = [1000.0]
    store = ci.MemoryIntakeStore()
    queue = ci.CaptureIntake(store, now=lambda: now[0], stage_root=lambda: str(tmp_path))
    org = _org()
    key = ha._capture_intake_tenant_key(org, None)
    for i in (0, 0, 1, 2, 3):
        now[0] += 1
        body = _body(i)
        queue.accept(org_id=org["org_id"], graph=None, session_id=body.session_id,
                     payload=body.model_dump(mode="json"))
    monkeypatch.setattr(ha, "_capture_intake_for_proj", lambda proj: queue)
    monkeypatch.setattr(ha, "_capture_intake_open_sdk", lambda org: _DummySDK())
    monkeypatch.setattr(ha, "_data_graph_name", lambda org: None)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_TASKS", set())
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_COUNTERS", queue.counters)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ORG_COOLDOWN", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE", {})
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE", 0.0)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_OVERLOAD_TRICKLE_ACTIVE", False)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 0)
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 16)
    monkeypatch.setattr(ha, "_CAPTURE_SESSIONS", {})
    monkeypatch.setenv("TORTOISE_CAPTURE_WORKER_DEADLINE_S", "0.1")
    monkeypatch.setenv("TORTOISE_CAPTURE_INTAKE_OVERLOAD_TRICKLE_S", "60")
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: True)
    return org, key, queue, now


def test_overdue_capture_keeps_its_session_while_other_turns_settle(
    monkeypatch: pytest.MonkeyPatch, stalled_queue,
):
    """A running thread survives its slot deadline and still owns its receipt."""
    org, key, queue, now = stalled_queue
    store = queue.store
    first, sibling, other, second, last = store.rows()
    calls = []
    gates = {first.session_id: threading.Event(), second.session_id: threading.Event()}

    async def capture(body, request, org, slot, **kwargs):
        calls.append(body.session_id)
        gate = gates.get(body.session_id)
        if gate is not None:
            await ha._run_capture_bounded(slot, gate.wait, 15)
        return {"status": "partial" if body.session_id == first.session_id else "ok"}

    monkeypatch.setattr(ha, "_capture_session_impl", capture)

    async def run():
        async def window():
            # Move the overload clocks without altering asyncio's monotonic clock.
            ha._CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE = 0.0
            ha._CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE[key] = time.monotonic() - 200
            await asyncio.wait_for(ha._capture_intake_drain(org, None, key), timeout=5)

        try:
            await window()
            orphan = queue.next_item(exclude_sessions=[first.session_id])
            assert orphan.item_id == other.item_id
            now[0] += ci.CAPTURE_INTAKE_RECLAIM_AFTER_S + 1
            session_key = ha._capture_session_key(org, first.session_id)
            assert session_key in ha._CAPTURE_SESSIONS
            await window()
            assert calls == [first.session_id, other.session_id]
            assert queue.counters.completed == 1
            assert [(r.item_id, r.attempts) for r in store.rows(state="extracting")] == [
                (first.item_id, 1)]
            assert store.rows(state="queued")[0].item_id == sibling.item_id
            assert store.rows(state="queued")[0].attempts == 0
            assert first.body() and sibling.body()
            # A second stuck worker must stop the driver from detaching again.
            pending = asyncio.create_task(window())
            async with asyncio.timeout(3):
                while second.session_id not in calls:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.25)
            assert not pending.done()
            gates[second.session_id].set()
            await pending
            assert last.session_id not in calls
            gates[first.session_id].set()
            await asyncio.gather(*ha._CAPTURE_INTAKE_TASKS)
            assert session_key not in ha._CAPTURE_SESSIONS
            assert ha._capture_in_flight_count() == 0
            assert queue.counters.completed == 2
            retry = next(r for r in store.rows() if r.item_id == first.item_id)
            assert retry.state == "queued" and retry.attempts == 1 and retry.body()
        finally:
            for gate in gates.values():
                gate.set()
            await asyncio.gather(*ha._CAPTURE_INTAKE_TASKS, return_exceptions=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", pool)
        asyncio.run(run())


def test_overdue_limit_is_global_but_session_exclusion_is_tenant_scoped(
    stalled_queue, monkeypatch, tmp_path,
):
    org, key, queue, now = stalled_queue
    peer = {**org, "org_id": "peer"}
    peer_key = ha._capture_intake_tenant_key(peer, None)
    other = ci.CaptureIntake(ci.MemoryIntakeStore(), now=lambda: now[0],
                             stage_root=lambda: str(tmp_path / "peer"))
    for i in (0, 1):
        now[0] += 1
        body = _body(i)
        other.accept(org_id="peer", graph=None, session_id=body.session_id,
                     payload=body.model_dump(mode="json"))
    stale = other.next_item()
    now[0] += ci.CAPTURE_INTAKE_RECLAIM_AFTER_S + 1
    monkeypatch.setattr(ha, "_capture_intake_open_sdk",
                        lambda org: _QueueSDK(other if org == peer else queue))
    monkeypatch.setattr(ha, "_capture_intake_for_proj", lambda proj: proj)
    gates = {key: asyncio.Event(), peer_key: asyncio.Event()}
    entered = asyncio.Event()
    calls = []
    overloaded = True

    async def capture(body, request, org, **kwargs):
        nonlocal overloaded
        calls.append((org["org_id"], body.session_id))
        if org == peer:
            entered.set()
            overloaded = True
        await gates[ha._capture_intake_tenant_key(org, None)].wait()
        return {"status": "ok"}

    monkeypatch.setattr(ha, "_capture_session_impl", capture)
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: overloaded)

    async def run():
        nonlocal overloaded
        try:
            await asyncio.wait_for(ha._capture_intake_drain(org, None, key, trickle=True), 5)
            overloaded = False
            driver = asyncio.create_task(ha._capture_intake_drain(peer, None, peer_key))
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.sleep(0.25)
            assert not driver.done()
            # The older job finishes first. The second can now detach, but the
            # initially healthy driver must yield to newly detected overload.
            gates[key].set()
            await asyncio.wait_for(driver, 5)
            assert calls == [(org["org_id"], stale.session_id), ("peer", stale.session_id)]
            assert other.store.rows(state="queued")[0].attempts == 0
        finally:
            for gate in gates.values():
                gate.set()
            await asyncio.gather(*ha._CAPTURE_INTAKE_TASKS, return_exceptions=True)
        assert queue.counters.completed == other.counters.completed == 1

    asyncio.run(run())


class _QueueSDK(_DummySDK):
    def __init__(self, queue):
        self.queue = queue

    def _get_proj(self):
        return self.queue


def test_cancelled_intake_keeps_a_running_worker_out_of_recovery(
    stalled_queue, monkeypatch,
):
    org, key, queue, now = stalled_queue
    first = queue.store.rows()[0]
    gate = threading.Event()
    started = asyncio.Event()
    calls = []

    async def capture(body, request, org, slot, **kwargs):
        calls.append(body.session_id)
        if len(calls) == 1:
            loop = asyncio.get_running_loop()

            def worker():
                loop.call_soon_threadsafe(started.set)
                gate.wait(15)

            await ha._run_capture_bounded(slot, worker)
        return {"status": "ok"}

    monkeypatch.setattr(ha, "_capture_session_impl", capture)

    async def run():
        try:
            drain = asyncio.create_task(ha._capture_intake_drain(org, None, key, trickle=True))
            await asyncio.wait_for(started.wait(), timeout=5)
            await asyncio.wait_for(drain, timeout=5)
            tasks = list(ha._CAPTURE_INTAKE_TASKS)
            assert len(tasks) == 1
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            assert tasks[0].cancelled()
            # Only the future hold protects this key once the watchdog
            # has returned capacity and the settlement has been cancelled.
            async with asyncio.timeout(5):
                while ha._capture_in_flight_count():
                    await asyncio.sleep(0.01)
            now[0] += ci.CAPTURE_INTAKE_RECLAIM_AFTER_S + 1
            monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)
            with pytest.raises(ha.HTTPException) as refused:
                ha._reserve_capture_slot(ha._capture_session_key(org, first.session_id))
            assert refused.value.status_code == 409
            await asyncio.wait_for(ha._capture_intake_drain(org, None, key), timeout=5)
            assert calls.count(first.session_id) == 1
            assert queue.store.rows(state="extracting")[0].item_id == first.item_id
            assert first.body()
        finally:
            gate.set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", pool)
        asyncio.run(run())
    assert not ha._CAPTURE_SESSIONS
    assert queue.reclaim() == 1


@pytest.mark.parametrize("success_first", [True, False])
def test_overlapping_receipts_preserve_org_cooldown(
    stalled_queue, monkeypatch, success_first,
):
    org, key, queue, _ = stalled_queue
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)
    calls = []
    release = asyncio.Event()
    late = asyncio.Event()

    async def capture(body, request, org, slot, **kwargs):
        calls.append(body.session_id)
        is_first = len(calls) == 1
        if is_first:
            await release.wait()
        elif not success_first:
            release.set()
            await late.wait()
        if is_first != success_first:
            raise ha.HTTPException(status_code=402, detail={"code": "quota_exceeded"})
        return {"status": "ok"}

    monkeypatch.setattr(ha, "_capture_session_impl", capture)

    async def run():
        async def sync_refusal():
            async with asyncio.timeout(5):
                while key not in ha._CAPTURE_INTAKE_ORG_COOLDOWN:
                    await asyncio.sleep(0.01)
            late.set()

        try:
            await asyncio.wait_for(asyncio.gather(
                ha._capture_intake_drain(org, None, key), sync_refusal()), timeout=6)
        finally:
            release.set()
            late.set()
            await asyncio.gather(*ha._CAPTURE_INTAKE_TASKS, return_exceptions=True)
        assert ha._capture_intake_in_cooldown(key)
        await ha._capture_intake_drain(org, None, key)
        assert len(calls) == 2
        assert len(queue.store.rows(state="queued")) == 3

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["park", "claim", "body"])
def test_refusal_stops_unstarted_probes(stalled_queue, monkeypatch, boundary):
    org, key, queue, _ = stalled_queue
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)
    release = asyncio.Event()
    parking = asyncio.Event()
    calls = []
    claims = []
    reads = []
    park = ha._capture_intake_park_sync
    offload = ha._graph_offload
    thread = asyncio.to_thread

    async def refuse(body, *args, **kwargs):
        calls.append(body.session_id)
        if boundary != "park":
            await release.wait()
        raise ha.HTTPException(status_code=402, detail={"code": "quota_exceeded"})

    async def gated_park(*args, **kwargs):
        parking.set()
        if boundary == "park":
            await release.wait()
        return await park(*args, **kwargs)

    async def claim(fn, *, op, **kwargs):
        item = await offload(fn, op=op, **kwargs)
        if op == "capture_intake.claim" and item:
            claims.append(item.item_id)
            if boundary == "claim" and len(claims) == 2:
                release.set()
                await parking.wait()
        return item

    async def read(fn, *args, **kwargs):
        item = getattr(fn, "__self__", None)
        reading = isinstance(item, ci.CaptureIntakeItem) and fn.__name__ == "body"
        if reading:
            reads.append(item.item_id)
        result = await thread(fn, *args, **kwargs)
        if boundary == "body" and reading and item.item_id in claims[1:]:
            release.set()
            await parking.wait()
        return result

    monkeypatch.setattr(ha, "_capture_session_impl", refuse)
    monkeypatch.setattr(ha, "_capture_intake_park_sync", gated_park)
    monkeypatch.setattr(ha, "_graph_offload", claim)
    monkeypatch.setattr(asyncio, "to_thread", read)

    async def run():
        try:
            await asyncio.wait_for(ha._capture_intake_drain(org, None, key), 5)
            assert ha._capture_intake_in_cooldown(key)
        finally:
            release.set()
            parking.set()
            await asyncio.gather(*ha._CAPTURE_INTAKE_TASKS, return_exceptions=True)
        assert len(claims) == (1 if boundary == "park" else 2)
        assert reads == (claims if boundary == "body" else claims[:1])
        assert len(calls) == 1
        assert len(queue.store.rows(state="failed")) == 1
        assert [r.attempts for r in queue.store.rows(state="queued")] == [0] * 4
        assert not ha._CAPTURE_SESSIONS

    asyncio.run(run())


def test_idle_single_slot_still_allows_sustained_trickle(stalled_queue, monkeypatch):
    org, key, queue, _ = stalled_queue
    monkeypatch.setattr(ha, "_CAPTURE_MAX_IN_FLIGHT", 1)
    ha._CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE[key] = time.monotonic() - 120

    async def capture(*args, **kwargs):
        assert ha._capture_in_flight_count() == 1
        return {"status": "ok"}

    monkeypatch.setattr(ha, "_capture_session_impl", capture)
    asyncio.run(ha._capture_intake_drain(org, None, key))
    assert queue.counters.completed == 1
    assert ha._capture_in_flight_count() == 0


@pytest.mark.parametrize("trickle", [True, False])
def test_busy_overload_trickle_keeps_interactive_headroom(stalled_queue, monkeypatch, trickle):
    org, key, queue, _ = stalled_queue
    monkeypatch.setattr(ha, "_capture_session_impl", _ok_busy_capture)
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 14)
    ha._CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE[key] = time.monotonic() - 120
    assert not ha._capture_intake_overload_trickle_due(key)
    asyncio.run(ha._capture_intake_drain(org, None, key, trickle=trickle))
    assert queue.counters.completed == 0
    ha._CAPTURE_INTAKE_OVERLOAD_DEFERRED_SINCE[key] -= 80
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 15)
    assert not ha._capture_intake_overload_trickle_due(key)
    asyncio.run(ha._capture_intake_drain(org, None, key, trickle=trickle))
    assert queue.counters.completed == 0
    monkeypatch.setattr(ha, "_CAPTURE_IN_FLIGHT", 14)
    assert ha._capture_intake_overload_trickle_due(key)
    asyncio.run(ha._capture_intake_drain(org, None, key, trickle=trickle))
    asyncio.run(ha._capture_intake_drain(org, None, key, trickle=trickle))
    assert queue.counters.completed == 1
    assert ha._capture_in_flight_count() == 14
    assert [r.attempts for r in queue.store.rows()] == [0] * 4

    # A live request can take the penultimate slot during the off-loop claim.
    claim = ha._capture_intake_claim_sync
    raced = []

    def raced_claim(org):
        item = claim(org)
        raced.append(item.item_id)
        ha._CAPTURE_IN_FLIGHT = 15
        return item

    monkeypatch.setattr(ha, "_capture_intake_claim_sync", raced_claim)
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_SLOT_WAIT_S", 0.001)
    ha._CAPTURE_INTAKE_OVERLOAD_GLOBAL_LAST_TRICKLE = 0.0
    ha._CAPTURE_INTAKE_OVERLOAD_LAST_TRICKLE[key] -= 200
    asyncio.run(ha._capture_intake_drain(org, None, key, trickle=trickle))
    assert raced == [queue.store.rows()[0].item_id]
    assert ha._capture_in_flight_count() == 15
    assert queue.counters.completed == 1
    assert [r.attempts for r in queue.store.rows(state="queued")] == [0] * 4


async def _ok_busy_capture(*args, **kwargs):
    assert ha._capture_in_flight_count() == 15
    return {"status": "ok"}
