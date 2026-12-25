"""#15148 — an abandoned retrieval leg's teardown must not move the breaker.

A leg the read declined at its deadline can still be running when the caller
closes the SDK/projection handle. Its query then raises a teardown error after
nobody will read the result. That outcome is not evidence about the backend:
it must not increment the process-global breaker and turn every tenant's dense
search keyword-only for the cooldown. A genuine failure BEFORE abandonment
must still trip the breaker, and the abandoned worker must still be neither
joined nor leaked (#10893).
"""
from __future__ import annotations

import concurrent.futures
import threading
import time
from types import SimpleNamespace

import pytest

from tortoise import search_engine as se

CAP_MS = 50
GUARD_S = 10.0
VEC = [0.1, 0.2, 0.3]


class _FakeGraph:
    """Minimal graph double: one query call, optionally gated then raising."""

    def __init__(self, *, started=None, release=None, exc=None, rows=(),
                 torn_down=False):
        self._started = started
        self._release = release
        self._exc = exc
        self._rows = list(rows)
        self.torn_down = torn_down
        self.query_calls: list[tuple] = []
        self.worker_thread: threading.Thread | None = None

    def transport_closed(self) -> bool:
        return self.torn_down

    def query(self, cypher, params=None, timeout=None):
        self.query_calls.append((cypher, params, timeout))
        if self._release is not None:
            self.worker_thread = threading.current_thread()
            self._started.set()
            if not self._release.wait(timeout=GUARD_S):
                raise AssertionError("teardown gate was never released")
        if self._exc is not None:
            raise self._exc
        return SimpleNamespace(result_set=list(self._rows))


@pytest.fixture(autouse=True)
def _reset_breakers():
    se.reset_circuit_breakers()
    yield
    se.reset_circuit_breakers()


def _run_chain(leg: str, graph, trace=None):
    if leg == "vector":
        return se.degradation_chain(
            graph, query="q", kind=None, query_vec=VEC,
            strategies={"vector": True}, elevated_timeout_ms=CAP_MS,
            leg_trace=trace)
    if leg == "fts":
        return se.degradation_chain(
            graph, query="q", kind=None, query_vec=None,
            strategies={"fts": True}, elevated_timeout_ms=CAP_MS,
            leg_trace=trace)
    return se.degradation_chain(
        graph, query=None, kind="claim", query_vec=None,
        strategies={"structural": True}, elevated_timeout_ms=CAP_MS,
        leg_trace=trace)


def _abandon_one_leg(leg: str, exc: BaseException,
                     torn_down: bool = True) -> list[dict]:
    """Abandon ``leg`` at the cap, then let its handle tear down and raise ``exc``."""
    release = threading.Event()
    started = threading.Event()
    # The handle starts live; caller teardown (if any) happens after the read
    # returns, exactly as sdk.close() runs in its finally block.
    graph = _FakeGraph(started=started, release=release, exc=exc,
                       torn_down=False)
    trace: list[dict] = []
    outcome: dict = {}

    def _read():
        outcome["results"] = _run_chain(leg, graph, trace)

    reader = threading.Thread(target=_read, name="abandoned-read")
    try:
        reader.start()
        assert started.wait(timeout=GUARD_S), "the leg never started"
        reader.join(timeout=GUARD_S / 3)
        # The read returned while the leg was still blocked — it declined the
        # result, and the caller's teardown is free to fire from here.
        assert not reader.is_alive(), "the read joined the leg it abandoned"
        assert not release.is_set()
        graph.torn_down = torn_down
    finally:
        release.set()
        if reader.is_alive():
            reader.join(timeout=GUARD_S)
    assert graph.worker_thread is not None
    graph.worker_thread.join(timeout=GUARD_S)
    assert not graph.worker_thread.is_alive()
    return trace


def _teardown_error_shapes() -> list[BaseException]:
    return [
        ConnectionError(
            "Error 2 connecting to socket. No such file or directory."),
        OSError("I/O operation on closed file"),
        BrokenPipeError("broken pipe"),
        concurrent.futures.CancelledError("cancelled"),
        RuntimeError("query handle closed after caller teardown"),
    ]


def test_an_abandoned_legs_teardown_error_never_moves_the_breaker():
    """Every chain leg + every teardown error shape: ignored, dense read stays."""
    for leg in ("vector", "fts", "structural"):
        for exc in _teardown_error_shapes():
            se.reset_circuit_breakers()
            trace = _abandon_one_leg(leg, exc)

            assert se._breaker(leg)._fails == 0, (
                f"{leg} breaker moved on abandoned {type(exc).__name__}: {exc}")
            assert not se._breaker(leg).is_open()
            assert [e["reason"] for e in trace
                    if e.get("leg") == leg and e.get("reason") == "timeout"], (
                "the abandoned leg was not recorded as timeout", trace)

            # A healthy read for the same leg still returns rows — the dense
            # leg is active, not `breaker_open`.
            healthy = _FakeGraph(rows=[("p1", 0.9)])
            follow = []
            results = _run_chain(leg, healthy, follow)
            score = 1.0 if leg == "structural" else 0.9
            assert results == {leg: [("p1", score)]}, results
            assert [e["reason"] for e in follow
                    if e.get("leg") == leg] == ["ok"], follow


def test_a_backend_failure_before_abandonment_still_trips_the_breaker():
    """A genuine fault that completes inside the cap still opens the breaker."""
    for leg in ("vector", "fts", "structural"):
        se.reset_circuit_breakers()
        failing = _FakeGraph(exc=RuntimeError("connection refused"))
        for _ in range(3):
            assert _run_chain(leg, failing) == {}

        assert se._breaker(leg).is_open(), f"{leg} breaker did not trip"
        healthy = _FakeGraph(rows=[("p1", 0.9)])
        trace: list[dict] = []
        assert _run_chain(leg, healthy, trace) == {}
        assert healthy.query_calls == []
        assert any(e.get("leg") == leg and e.get("reason") == "breaker_open"
                   for e in trace), trace


def test_bm25_goes_through_the_same_abandonment_gate():
    """BM25 shares the gate: ignored on teardown, trips when not."""
    graph = _FakeGraph(exc=BrokenPipeError("broken pipe"), torn_down=True)
    abandoned = se._LegAbandonment(graph)
    abandoned.abandon()
    worker = threading.Thread(
        target=se._bind_leg_abandonment(abandoned, se.run_bm25_query),
        args=(graph, "query"))
    worker.start()
    worker.join(timeout=GUARD_S)
    assert not worker.is_alive()
    assert se._breaker("bm25")._fails == 0
    assert not se._breaker("bm25").is_open()

    # Same failure with no abandonment signal is a genuine backend fault.
    failing = _FakeGraph(exc=BrokenPipeError("broken pipe"))
    assert se.run_bm25_query(failing, "query") == []
    assert se._breaker("bm25")._fails == 1

    for _ in range(2):
        se.run_bm25_query(failing, "query")
    assert se._breaker("bm25").is_open()


def test_three_abandoned_tenants_leave_another_tenants_dense_read_active():
    """Multi-tenant isolation: one tenant's closed handle cannot poison others."""
    errors = _teardown_error_shapes()[:3]
    for exc in errors:
        _abandon_one_leg("vector", exc)

    assert se._breaker("vector")._fails == 0
    assert not se._breaker("vector").is_open()

    # Tenant B's dense read runs healthy and is not reported breaker_open.
    healthy = _FakeGraph(rows=[("tenant-b-point", 0.9)])
    trace: list[dict] = []
    assert _run_chain("vector", healthy, trace) == {
        "vector": [("tenant-b-point", 0.9)]}
    assert [e["reason"] for e in trace
            if e.get("leg") == "vector"] == ["ok"], trace


def test_a_wedged_backend_with_a_live_handle_still_trips_the_breaker():
    """Post-deadline failures on an open handle still count (wedged-DB guard)."""
    for _ in range(3):
        _abandon_one_leg("vector", TimeoutError("backend query timed out"),
                         torn_down=False)
    assert se._breaker("vector").is_open()

    healthy = _FakeGraph(rows=[("p1", 0.9)])
    trace: list[dict] = []
    assert _run_chain("vector", healthy, trace) == {}
    assert healthy.query_calls == []
    assert any(e.get("leg") == "vector" and e.get("reason") == "breaker_open"
               for e in trace), trace


def test_transport_closed_separates_caller_teardown_from_a_shared_pool():
    """The breaker's teardown signal distinguishes the two close shapes.

    A closed own-client projection tore its transport down (ignore the
    abandoned failure); a closed projection on a SHARED host pool removed no
    transport, so a late outcome there is still backend health evidence.
    """
    from tortoise.projection import FalkorProjection

    class _Db:
        def __init__(self):
            self.closed = 0

        def close(self):
            self.closed += 1

    def _proj(shared: bool):
        p = object.__new__(FalkorProjection)
        p._closed = False
        p._db_shared = shared
        p.db = _Db()
        return p

    own = _proj(shared=False)
    assert own.transport_closed() is False
    own.close()
    assert own.db.closed == 1
    assert own.transport_closed() is True

    shared = _proj(shared=True)
    shared.close()
    assert shared.db.closed == 0, "a shared pool must outlive the projection"
    assert shared.transport_closed() is False


def test_a_live_handle_abandoned_half_open_probe_keeps_the_single_probe():
    """A live-handle probe stays the one in-flight probe until its outcome."""
    failing = _FakeGraph(exc=RuntimeError("connection refused"))
    for _ in range(3):
        _run_chain("vector", failing)
    breaker = se._breaker("vector")
    breaker._open_until = time.monotonic() - 1.0

    release = threading.Event()
    started = threading.Event()
    graph = _FakeGraph(started=started, release=release,
                       exc=TimeoutError("query timed out"), torn_down=False)
    trace: list[dict] = []
    reader = threading.Thread(target=lambda: _run_chain("vector", graph, trace))
    try:
        reader.start()
        assert started.wait(timeout=GUARD_S)
        reader.join(timeout=GUARD_S / 3)
        assert not reader.is_alive() and not release.is_set()
        assert breaker._probing, (
            "a live-handle abandoned probe must keep the single-probe permit")

        other = _FakeGraph(rows=[("p2", 0.9)])
        other_trace: list[dict] = []
        assert _run_chain("vector", other, other_trace) == {}
        assert other.query_calls == []
        assert any(e.get("reason") == "breaker_open" for e in other_trace)
    finally:
        release.set()
        reader.join(timeout=GUARD_S)
    assert graph.worker_thread is not None
    graph.worker_thread.join(timeout=GUARD_S)
    assert breaker.is_open()


def test_an_abandoned_half_open_probe_returns_its_permit():
    """A discarded HALF_OPEN probe must not latch the breaker shut forever."""
    failing = _FakeGraph(exc=RuntimeError("connection refused"))
    for _ in range(3):
        _run_chain("vector", failing)
    breaker = se._breaker("vector")
    assert breaker.is_open()
    breaker._open_until = time.monotonic() - 1.0  # cooldown expired → HALF_OPEN

    _abandon_one_leg("vector", BrokenPipeError("broken pipe"))

    assert breaker._fails == 3, "an abandoned probe outcome was counted"
    assert not breaker._probing, "the abandoned probe permit was never returned"

    healthy = _FakeGraph(rows=[("after-probe", 0.9)])
    trace: list[dict] = []
    assert _run_chain("vector", healthy, trace) == {
        "vector": [("after-probe", 0.9)]}
    assert [e["reason"] for e in trace
            if e.get("leg") == "vector"] == ["ok"], trace
