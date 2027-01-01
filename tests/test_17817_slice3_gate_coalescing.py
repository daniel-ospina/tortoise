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
        await asyncio.sleep(0)
        assert ("hang",) not in ha._GATE_FLIGHTS[loop], (
            "a cancelled flight leaked its registry entry")

    asyncio.run(_run())


def test_single_flight_replaces_a_finished_task_under_its_key() -> None:
    ha = _ha()

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        loop = asyncio.get_running_loop()

        async def _one():
            return 1

        done = loop.create_task(_one())
        await done
        # The window before the settle callback runs: a done task still named
        # under the key. The next caller must start a FRESH flight, not reuse it.
        ha._GATE_FLIGHTS.setdefault(loop, {})[("race",)] = done
        calls: list[int] = []

        async def _new():
            calls.append(1)
            return 2

        assert await ha._single_flight(("race",), _new) == 2
        assert calls == [1], "a finished flight was reused as a cached result"
        await asyncio.sleep(0)
        assert ("race",) not in ha._GATE_FLIGHTS.get(loop, {})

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
            resolves.append((org.get("org_id"), org.get("graph_id")))
            return True, "team", {"capture_extract": True}

        monkeypatch.setattr(ha, "_capture_gate_resolution", _resolve)

        org = {"org_id": "o1", "graph_id": "g1"}
        tasks = [asyncio.create_task(ha._session_recording_allowed_off_loop(org))
                 for _ in range(4)]
        for _ in range(100):
            if offloads:
                break
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        assert offloads.count("session_recording_allowed") == 1
        assert resolves == [("o1", "g1")]
        assert all(r == (True, "team", {"capture_extract": True})
                   for r in results)
        assert results[0][2] is not results[1][2], (
            "waiters shared the mutable onboarding state dict")

        # A different graph_id is a DIFFERENT key (the recording override reads
        # org + graph_id), so it is not served from the first flight.
        await ha._session_recording_allowed_off_loop(
            {"org_id": "o1", "graph_id": "g2"})
        assert resolves[-1] == ("o1", "g2")

    asyncio.run(_run())


def test_points_count_read_coalesces_and_never_caches_a_verdict(monkeypatch) -> None:
    ha = _ha()
    from tortoise import quota

    async def _run() -> None:
        ha._reset_gate_flights_for_tests()
        counts: list[int] = []
        release = asyncio.Event()

        monkeypatch.setattr(quota, "count_org_usage",
                            lambda *a, **k: (counts.append(1), 42)[1])

        async def _offload(fn, *, op=None, timeout=None):
            counts.append(-1)
            await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_graph_offload", _offload)
        sdk = types.SimpleNamespace(_graph_name="org_o1_g1", _namespace="o1")
        tasks = [asyncio.create_task(ha._capture_points_count_off_loop("o1", sdk))
                 for _ in range(5)]
        for _ in range(100):
            if counts:
                break
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(*tasks)
        assert results == [42] * 5
        assert counts.count(1) == 1 and counts.count(-1) == 1, (
            "the concurrent count burst ran more than one scan")

        # A later call re-reads (no TTL cache; #16804's rule preserved).
        counts.clear()
        assert await ha._capture_points_count_off_loop("o1", sdk) == 42
        assert counts.count(1) == 1

        # A different resolved SDK graph is a different key (#8906/#10180).
        counts.clear()
        release.clear()
        other = types.SimpleNamespace(_graph_name="org_o1_g2", _namespace="o1")
        t_other = asyncio.create_task(
            ha._capture_points_count_off_loop("o1", other))
        for _ in range(100):
            if counts:
                break
            await asyncio.sleep(0)
        release.set()
        assert await t_other == 42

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
            return None

        monkeypatch.setattr(quota, "check_extraction_allowance", _allowance)

        async def _cp(fn, *, op=None, unavailable=None, **kw):
            await release.wait()
            return fn()

        monkeypatch.setattr(ha, "_cp_offload", _cp)
        carried = {"org_id": "o1", "tier": "pro", "max_extraction_tokens": 100}
        tasks = [asyncio.create_task(ha._check_extraction_off_loop(
            carried, op="check", allow_pause=True)) for _ in range(4)]
        for _ in range(100):
            if checked:
                break
            await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(*tasks) == [None] * 4
        assert len(checked) == 1, (
            "concurrent extraction-allowance checks were not coalesced")

        # Different token cap is a different key (never share across caps).
        other = {**carried, "max_extraction_tokens": 200}
        assert await ha._check_extraction_off_loop(
            other, op="check", allow_pause=True) is None
        assert checked[-1][1] == 200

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
