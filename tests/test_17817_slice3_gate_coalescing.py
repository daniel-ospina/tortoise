"""#17817 Slice 3 — async single-flight for the capture gate's read-only reads.

The over-capacity door runs the entry gates on the request path, so under
saturation a burst of concurrent requests repeated the same read-only
tenant-level reads per request. These tests pin the coalescer contract
(one flight per key per loop, shielded waiters, failure propagation with no
negative cache, per-waiter copies, loop isolation, identity-guarded cleanup)
and the three coalesced reads: the recording-gate resolution, the points-count
READ (never a verdict), and the extraction-allowance check.
"""
from __future__ import annotations

import asyncio
import threading
import types

import pytest
from fastapi import HTTPException


def _ha():
    from tortoise import hosted_api as ha
    return ha


# ── the coalescer itself ────────────────────────────────────────────────────

def test_single_flight_coalesces_concurrent_calls_and_copies_results() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[int] = []
        release = asyncio.Event()

        async def _factory():
            calls.append(1)
            await release.wait()
            return {"value": 1, "nested": [1, 2]}

        tasks = [asyncio.create_task(ha._single_flight(("k",), _factory))
                 for _ in range(5)]
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0)
        assert calls == [1], f"the burst ran {len(calls)} flights, expected 1"
        release.set()
        results = await asyncio.gather(*tasks)
        assert all(r == {"value": 1, "nested": [1, 2]} for r in results)
        assert results[0] is not results[1]
        results[0]["nested"].append(3)
        assert results[1]["nested"] == [1, 2], (
            "waiters shared one mutable result object")

        # No TTL / no cache: a later call re-reads.
        calls.clear()

        async def _fresh():
            calls.append(2)
            return 7

        assert await ha._single_flight(("k",), _fresh) == 7
        assert calls == [2]
        await asyncio.sleep(0)
        assert not ha._GATE_FLIGHTS.get(asyncio.get_running_loop()), (
            "the completed flight was not removed from the registry")

    asyncio.run(_run())


def test_single_flight_waiter_cancel_does_not_cancel_flight_or_other_waiters() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        async def _factory():
            calls.append(1)
            started.set()
            await release.wait()
            return {"v": 1}

        first = asyncio.create_task(ha._single_flight(("c",), _factory))
        await started.wait()
        second = asyncio.create_task(ha._single_flight(("c",), _factory))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == {"v": 1}, (
            "one waiter's cancellation took the shared flight down")
        assert calls == [1]

    asyncio.run(_run())


def test_single_flight_failure_reaches_every_waiter_and_clears() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        calls: list[int] = []
        release = asyncio.Event()

        async def _boom():
            calls.append(1)
            await release.wait()
            raise HTTPException(status_code=409, detail="conflict")

        tasks = [asyncio.create_task(ha._single_flight(("f",), _boom))
                 for _ in range(3)]
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0)
        release.set()
        for task in tasks:
            with pytest.raises(HTTPException) as excinfo:
                await task
            assert excinfo.value.status_code == 409
        assert calls == [1], "the failing flight was not coalesced"

        calls.clear()

        async def _ok():
            calls.append(2)
            return 5

        assert await ha._single_flight(("f",), _ok) == 5, (
            "a failed flight was cached as a negative verdict")
        assert calls == [2]

    asyncio.run(_run())


def test_single_flight_cancelled_flight_clears_without_callback_error() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        loop = asyncio.get_running_loop()
        callback_errors: list[dict] = []
        loop.set_exception_handler(
            lambda _loop, context: callback_errors.append(context))
        started = asyncio.Event()

        async def _hang():
            started.set()
            await asyncio.Event().wait()

        waiter = asyncio.create_task(ha._single_flight(("hang",), _hang))
        await started.wait()
        assert ("hang",) in ha._GATE_FLIGHTS[loop]
        flight = ha._GATE_FLIGHTS[loop][("hang",)]
        flight.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        for _ in range(3):
            await asyncio.sleep(0)
        assert ("hang",) not in ha._GATE_FLIGHTS[loop], (
            "a cancelled flight leaked its registry entry")
        assert not callback_errors, (
            "the done callback raised into the event loop: "
            f"{callback_errors}")

    asyncio.run(_run())


def test_single_flight_replaces_a_finished_task_under_its_key() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        loop = asyncio.get_running_loop()
        key = ("race",)
        replacement_started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []
        replacements: list[asyncio.Task] = []

        async def _replacement():
            calls.append("replacement")
            replacement_started.set()
            await release.wait()
            return 2

        async def _unexpected():
            calls.append("unexpected")
            return 3

        async def _one():
            # Queue the replacement caller before this task queues its settle
            # callback. It finds a finished flight whose cleanup is queued.
            replacements.append(loop.create_task(
                ha._single_flight(key, _replacement)))
            return 1

        assert await ha._single_flight(key, _one) == 1
        try:
            await asyncio.wait_for(replacement_started.wait(), timeout=1)
            waiter = loop.create_task(ha._single_flight(key, _unexpected))
            await asyncio.sleep(0)
        finally:
            release.set()
            replacement_results = await asyncio.gather(*replacements)
        assert replacement_results == [2]
        assert await waiter == 2
        assert calls == ["replacement"]
        assert key not in ha._GATE_FLIGHTS.get(loop, {})

    asyncio.run(_run())


def test_single_flight_loops_in_different_threads_never_share_a_flight() -> None:
    ha = _ha()
    ha._reset_gate_flights_for_tests()
    barrier = threading.Barrier(2, timeout=5.0)
    calls: list[int] = []
    lock = threading.Lock()
    out: list[int] = []

    def _worker() -> None:
        async def _factory():
            with lock:
                calls.append(1)
            barrier.wait()
            return 1

        async def _run():
            return await ha._single_flight(("same-key",), _factory)

        out.append(asyncio.run(_run()))

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10.0)
        assert not t.is_alive()
    assert out == [1, 1]
    assert len(calls) == 2, (
        "two event loops on different threads joined one flight "
        "(cross-loop task use)")


# ── coalesced gate reads ────────────────────────────────────────────────────

def test_gate_resolution_coalesces_per_org_and_graph(monkeypatch) -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        offloads: list[str] = []
        resolves: list[tuple] = []
        release = asyncio.Event()

        async def _offload(fn, *, op=None, timeout=None):
            offloads.append(op)
            await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_graph_offload", _offload)

        def _resolve(org):
            graph = org["graph_id"]
            resolves.append((org["org_id"], graph))
            return graph == "g1", "team", {"capture_extract": True}

        monkeypatch.setattr(ha, "_capture_gate_resolution", _resolve)

        org = {"org_id": "o1", "graph_id": "g1"}
        tasks = [asyncio.create_task(ha._session_recording_allowed_off_loop(org))
                 for _ in range(4)]
        await asyncio.sleep(0)
        other = asyncio.create_task(ha._session_recording_allowed_off_loop(
            {**org, "graph_id": "g2"}))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        assert await other == (False, "team", {"capture_extract": True})
        assert offloads == ["session_recording_allowed"] * 2
        assert sorted(resolves) == [("o1", "g1"), ("o1", "g2")]
        assert results == [(True, "team", {"capture_extract": True})] * 4
        assert results[0][2] is not results[1][2], (
            "waiters shared the mutable onboarding state dict")

    asyncio.run(_run())


def test_points_count_read_coalesces_and_never_caches_a_verdict(monkeypatch) -> None:
    ha = _ha()
    from tortoise import quota

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        scans: list[str] = []
        offloads: list[str] = []
        release = asyncio.Event()

        def _count(org, resource, *, sdk):
            scans.append(sdk._graph_name)
            return {"org_o1_g1": 42, "org_o1_g2": 17}[sdk._graph_name]

        monkeypatch.setattr(quota, "count_org_usage", _count)

        async def _offload(fn, *, op=None, timeout=None):
            offloads.append(op)
            await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_graph_offload", _offload)
        sdk = types.SimpleNamespace(_graph_name="org_o1_g1", _namespace="o1")
        other = types.SimpleNamespace(_graph_name="org_o1_g2", _namespace="o1")
        tasks = [asyncio.create_task(ha._capture_points_count_off_loop("o1", sdk))
                 for _ in range(5)]
        await asyncio.sleep(0)
        other_task = asyncio.create_task(
            ha._capture_points_count_off_loop("o1", other))
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*tasks) == [42] * 5
        assert await other_task == 17
        assert sorted(scans) == ["org_o1_g1", "org_o1_g2"]
        assert len(offloads) == 2

        assert await ha._capture_points_count_off_loop("o1", sdk) == 42
        assert scans[2:] == ["org_o1_g1"]

    asyncio.run(_run())


def test_extraction_allowance_coalesces_on_closed_inputs(monkeypatch) -> None:
    ha = _ha()
    from tortoise import quota, supabase_control

    monkeypatch.setattr(supabase_control, "is_supabase_enabled", lambda: True)

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        checked: list[tuple] = []
        release = asyncio.Event()

        def _allowance(carried, *, allow_pause=False):
            checked.append((carried.get("org_id"),
                            carried.get("max_extraction_tokens"),
                            carried.get("_extraction_is_monthly"), allow_pause))
            return ("monthly", None) if (
                carried["max_extraction_tokens"] == 100) else None

        monkeypatch.setattr(quota, "check_extraction_allowance", _allowance)

        async def _cp(fn, *, op=None, unavailable=None, **kw):
            await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_cp_offload", _cp)
        carried = {"org_id": "o1", "tier": "pro", "max_extraction_tokens": 100}
        tasks = [asyncio.create_task(ha._check_extraction_off_loop(
            carried, op="check", allow_pause=True)) for _ in range(4)]
        await asyncio.sleep(0)
        other = asyncio.create_task(ha._check_extraction_off_loop(
            {**carried, "max_extraction_tokens": 200}, op="check", allow_pause=True))
        await asyncio.sleep(0)
        unpaused = asyncio.create_task(ha._check_extraction_off_loop(
            carried, op="check", allow_pause=False))
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*tasks) == [("monthly", None)] * 4
        assert await other is None
        assert await unpaused == ("monthly", None)
        assert sorted(checked) == [
            ("o1", 100, None, False),
            ("o1", 100, None, True),
            ("o1", 200, None, True),
        ]

    asyncio.run(_run())


def test_probe_runs_on_the_dedicated_gate_read_executor(monkeypatch) -> None:
    ha = _ha()

    class _FakeProj:
        required_embedding_dim = 8

        class _G:
            def __init__(self, seen):
                self._seen = seen

            def query(self, *a, **k):
                self._seen["thread"] = threading.current_thread().name

                class _R:
                    result_set = ((0, None, None, None, None, None),)

                return _R()

        def __init__(self, seen):
            self.g = self._G(seen)

    seen: dict = {}

    class _FakeSDK:
        def _get_proj(self):
            return _FakeProj(seen)

    async def _sdk(_org):
        return _FakeSDK()

    async def _open_hosted(_sdk, _sid):
        return None

    monkeypatch.setattr(ha, "_data_sdk_offloaded", _sdk)
    monkeypatch.setattr(ha._checkpoint, "open_hosted", _open_hosted)
    asyncio.run(ha._capture_session_probe_off_loop(
        {"org_id": "o1"}, "s-probe-thread"))
    assert seen["thread"].startswith("tortoise-capture-gate-read"), (
        f"the probe ran on {seen['thread']!r}, not the dedicated gate-read lane")


def test_dispose_capture_executor_shuts_down_gate_read_lane(monkeypatch) -> None:
    ha = _ha()
    executed: list[str] = []

    class _FakeExecutor:
        def __init__(self, name: str):
            self.name = name

        def shutdown(self, **kwargs):
            if kwargs == {"wait": False, "cancel_futures": True}:
                executed.append(self.name)

    names = [
        "_CAPTURE_EXECUTOR", "_CAPTURE_VOCAB_EXECUTOR",
        "_CAPTURE_WRITE_EXECUTOR", "_ONBOARDING_WRITE_EXECUTOR",
        "_WEBSITE_SEED_EXECUTOR", "_AUDIT_EXECUTOR", "_METERING_EXECUTOR",
        "_INTERACTIVE_WRITE_EXECUTOR", "_SESSION_COMMIT_EXECUTOR",
        "_DOCUMENT_INGEST_EXECUTOR", "_CAPTURE_REFUSAL_EXECUTOR",
        "_CAPTURE_GATE_EXECUTOR", "_CAPTURE_GATE_READ_EXECUTOR",
        "_CAPTURE_CPU_EXECUTOR", "_CAPTURE_INTAKE_EXECUTOR",
    ]
    for name in names:
        monkeypatch.setattr(ha, name, _FakeExecutor(name))

    ha._dispose_capture_executor()

    assert sorted(executed) == sorted(names), (
        "shutdown must cancel queued work on every capture lane, including the "
        "dedicated gate-read lane")
