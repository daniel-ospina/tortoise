"""degradation_chain elevated-timeout test (issue #316 review, P2).

The elevated_timeout_ms benchmark override must actually ELEVATE the
measurement window: with strategy runners still running at the default 500ms
collective cap, the cap drops them (as_completed times out → partial results),
while elevated_timeout_ms lets them complete. Uses monkeypatched strategy
runners — no graph, no DB.

#5049 — the CENSORED verdict is a function of a CONDITION, never of a tight
wall-clock margin. The previous form raced a ``time.sleep(0.6)`` leg against the
500ms cap: the collector's post-deadline second-chance sweep re-reads
``future.done()``, so on a loaded shard a >100ms scheduling delay made the leg
read as done and the assertion flipped (the main-red flake this file caused,
``assert {'fts','structural'} == {'structural'}``). The slow legs are now GATED
on a ``threading.Event`` that the product itself opens — through the
caller-supplied leg trace it appends to *after* its sweep has sealed every
verdict (``_ReleaseOnTimeout``) — so no amount of machine load can move the
censored verdict.

Note: the executor a censored call runs its legs on is
``search_engine._leg_executor``, which does **NOT** join a worker this call has
already declined to wait for (#10893) — it calls ``shutdown(wait=False)``
exactly while a straggler is still running. So the censored call returns at the
cap while the gated legs are still blocked, and this file's gate is opened by
the product's own sealed timeout record so that the *stragglers* are released
promptly rather than by a harness timer. The gate wait carries a generous,
fail-loud guard, so a harness bug can never hang the suite. The pre-#10893
behaviour (a ``__exit__`` join) is what
``test_the_censored_read_does_not_wait_out_a_straggler`` pins out.
"""
from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from tortoise.search_engine import (
    BELOW_RELEVANCE_FLOOR,
    degradation_chain,
    reset_circuit_breakers,
)

pytestmark = pytest.mark.bench

#: The pre-registered collective cap in search_engine.degradation_chain (ms).
DEFAULT_CAP_MS = 500

#: The elevated benchmark window under test (ms).
ELEVATED_CAP_MS = 5000

#: Guard on how long a gated leg waits for the gate to open. This is NOT a
#: verdict margin — the censored gate is opened causally by the product's own
#: sealed timeout record, so it is reached immediately (measured: the censored
#: call returns at ~0.51s). It exists only so a harness bug (a gate that is
#: never opened) fails loud instead of letting a gated leg block forever. Since
#: #10893 the read does not JOIN a straggler, so this guard is about the harness's
#: own worker thread, not about an executor join.
_GATE_GUARD_S = 30.0

#: When the ELEVATED call's gate opens, measured from the gated legs starting.
#: A multiple of the default cap — NOT a tight margin: the legs must still be
#: running well past the 500ms default cap (so a change that ignores
#: elevated_timeout_ms genuinely drops them) and finish well inside the 5000ms
#: elevated cap. The elevated column was never the flake site; the censored
#: column is (see the module docstring).
_ELEVATED_RELEASE_AFTER_S = 3 * (DEFAULT_CAP_MS / 1000.0)

#: The collective cap used by the post-deadline-rescan test (ms). Smaller than
#: the default only to keep this file's wall clock down: the CONTRACT under test
#: (the rescan collects a leg that is done by the time it looks, and does not
#: seal a timeout for it) is the same code path at any cap, and the post-deadline
#: window is HELD by the harness rather than raced for (#6842), so the cap value
#: cannot move the verdict.
_RESCAN_CAP_MS = 50


class _ReleaseOnTimeout(list):
    """A leg trace whose first ``reason="timeout"`` record opens ``gate``.

    ``degradation_chain`` appends one entry per timed-out leg to the caller's
    trace *after* its post-deadline second-chance sweep has sealed every
    verdict, so opening the gate here cannot change the censored verdict — it
    only RELEASES the gated stragglers (pre-#10893 it existed to let the
    executor's join-on-exit complete; since #10893 the read does not wait for
    them, so the release is housekeeping). That keeps the release a function of
    the code under test's own sealed verdict rather than of a wall-clock margin
    (#5049).
    """

    def __init__(self, gate: threading.Event) -> None:
        super().__init__()
        self._gate = gate

    def append(self, entry: dict) -> None:
        super().append(entry)
        if entry.get("reason") == "timeout":
            self._gate.set()


@pytest.fixture(autouse=True)
def _reset_breakers():
    """Circuit breakers are module-level and persist across tests (#249); a
    vector strategy that fails in an earlier test (e.g. no index in the
    embedded env) trips the breaker and silently skips vector in later
    tests. Reset before each test so strategy filtering is per-test."""
    reset_circuit_breakers()
    yield
    reset_circuit_breakers()


def test_elevated_timeout_collects_more_than_censored(monkeypatch):
    """A strategy still running at the 500ms collective cap is dropped, but is
    collected under elevated_timeout_ms — proving the override actually
    elevates the measurement window (more strategies → more collected rows)."""
    gate = threading.Event()
    legs_started = threading.Event()
    seen_timeout_ms: dict[str, list[int]] = {
        "fts": [], "vector": [], "structural": [],
    }

    def _gated(name, result):
        """A runner that cannot finish until the harness opens ``gate``."""

        def runner(*args, timeout_ms=DEFAULT_CAP_MS, leg_trace=None, **kwargs):
            seen_timeout_ms[name].append(timeout_ms)
            legs_started.set()
            if not gate.wait(timeout=_GATE_GUARD_S):
                raise AssertionError(
                    f"the {name} gate was never opened — the harness is at fault"
                )
            return result

        return runner

    def fast_structural(graph, kind, entity_type="point", limit=20,
                        timeout_ms=DEFAULT_CAP_MS, excluded_statuses=None,
                        leg_trace=None):
        seen_timeout_ms["structural"].append(timeout_ms)
        return [("p3", 0.5)]

    monkeypatch.setattr("tortoise.search_engine.run_fts_query",
                        _gated("fts", [("p1", 1.0)]))
    monkeypatch.setattr("tortoise.search_engine.run_vector_query",
                        _gated("vector", [("p2", 0.9)]))
    monkeypatch.setattr("tortoise.search_engine.run_structural_query",
                        fast_structural)

    strategies = {"fts": True, "vector": True, "structural": True}

    # ── Censored (default 500ms cap) ──────────────────────────────────────
    # The gate is CLOSED and only the product's own sealed timeout verdict
    # opens it, so the collector cannot observe the slow legs as done however
    # long the shard stalls.
    trace = _ReleaseOnTimeout(gate)
    censored = degradation_chain(
        graph=None, query="q", kind="claim", query_vec=[0.1, 0.2, 0.3],
        strategies=strategies, leg_trace=trace,
    )
    assert gate.is_set(), "the censored gate was never opened by the timeout record"
    assert set(censored) == {"structural"}
    # …and the dropped legs were dropped FOR THE TIMEOUT REASON (not silently
    # absent), which is the verdict the product sealed.
    assert {e["leg"] for e in trace if e["reason"] == "timeout"} == {"fts", "vector"}

    # ── Elevated (5000ms window) ──────────────────────────────────────────
    # Re-arm the gate; open it only once the legs are running and well past the
    # DEFAULT cap, so what collects them is the elevated window.
    gate.clear()
    legs_started.clear()

    def _open_after_default_cap():
        if not legs_started.wait(timeout=_GATE_GUARD_S):
            return
        time.sleep(_ELEVATED_RELEASE_AFTER_S)
        gate.set()

    releaser = threading.Thread(target=_open_after_default_cap, daemon=True)
    releaser.start()
    try:
        elevated = degradation_chain(
            graph=None, query="q", kind="claim", query_vec=[0.1, 0.2, 0.3],
            strategies=strategies, elevated_timeout_ms=ELEVATED_CAP_MS,
            leg_trace=_ReleaseOnTimeout(gate),
        )
    finally:
        releaser.join(timeout=_GATE_GUARD_S)

    assert set(elevated) == {"fts", "vector", "structural"}
    # The elevated column collected strictly more strategy results than the
    # censored column.
    assert len(elevated) > len(censored)
    # The override reaches the runners themselves — the mechanism the elevated
    # window depends on — independent of any timing.
    assert all(
        seen == [DEFAULT_CAP_MS, ELEVATED_CAP_MS]
        for seen in seen_timeout_ms.values()
    ), seen_timeout_ms


def test_post_deadline_rescan_collects_a_late_leg(monkeypatch):
    """#6851: the collective cap bounds the WAIT, not the COLLECTION.

    A leg that was NOT done at the deadline but IS done by the post-deadline
    rescan is COLLECTED — and is NOT recorded as ``timeout``. The pre-#6851
    comment in the ``except TimeoutError`` arm claimed such a future was
    "discarded AND self-recorded as timeout"; the loop beneath it collects it.
    That misreading is what let #6842 assert a deterministic boundary the
    product never promised, so the contract is pinned here rather than left to
    prose — a later "make the code match the old comment" change now has to
    break a test, i.e. be deliberate.

    ⛔ THE ORDERING IS HELD, NOT RACED. "Finished after the deadline but before
    the rescan" is a window of scheduling overshoot, and #6842 is the proof that
    a margin cannot be relied on to land inside it. So the REAL ``as_completed``
    still fires the REAL deadline here — the wait, the timeout and the partial
    yield are all the product's own code path — and the wrapper only HOLDS that
    boundary, inside its own ``except TimeoutError`` (exactly where production
    gains its overshoot, and before the product's arm runs), until the
    straggler's future is provably done: ``result()`` returns only once it is,
    so the rescan is guaranteed to look at a done future whichever way the
    scheduler goes.
    """
    gate = threading.Event()
    real_as_completed = concurrent.futures.as_completed

    def gated_fts(graph, query, entity_type="point", limit=20,
                  timeout_ms=DEFAULT_CAP_MS, excluded_statuses=None,
                  keep_numeric=False, leg_trace=None):
        """A leg that cannot finish until the held deadline releases it."""
        assert gate.wait(timeout=_GATE_GUARD_S), (
            "the fts gate was never opened — the harness is at fault"
        )
        if leg_trace is not None:
            # Mirror the real runners: the worker records into its PRIVATE list
            # as it finishes, and the merge relays that list ONLY for a leg that
            # was collected rather than discarded as timed out.
            leg_trace.append({"leg": "fts", "reason": "ok", "count": 1})
        return [("p1", 1.0)]

    def fast_structural(graph, kind, entity_type="point", limit=20,
                        timeout_ms=DEFAULT_CAP_MS, excluded_statuses=None,
                        leg_trace=None):
        return [("p3", 0.5)]

    def held_deadline(fs, timeout=None):
        """The product's own wait, with the post-deadline window held open."""
        futures = list(fs)
        try:
            yield from real_as_completed(futures, timeout=timeout)
        except concurrent.futures.TimeoutError:
            pending = [f for f in futures if not f.done()]
            assert pending, (
                "the deadline fired with nothing pending — the harness is at "
                "fault"
            )
            # Release the straggler(s) and block until each is DONE. Not a
            # sleep: result() is the synchronisation, so there is no window in
            # which the rescan could sample a not-yet-done future.
            gate.set()
            for future in pending:
                future.result(timeout=_GATE_GUARD_S)
            raise

    monkeypatch.setattr("tortoise.search_engine.run_fts_query", gated_fts)
    monkeypatch.setattr("tortoise.search_engine.run_structural_query",
                        fast_structural)
    monkeypatch.setattr("concurrent.futures.as_completed", held_deadline)

    trace: list[dict] = []
    collected = degradation_chain(
        graph=None, query="q", kind="claim", query_vec=None,
        strategies={"fts": True, "structural": True},
        elevated_timeout_ms=_RESCAN_CAP_MS, leg_trace=trace,
    )

    # The straggler was provably still running when the deadline fired (only
    # the held deadline could release it) and is nonetheless in the result…
    assert set(collected) == {"fts", "structural"}, collected
    # …and it was collected, NOT censored: no timeout entry was sealed for it,
    # and its own late private-list entry was merged. This is the half the
    # pre-#6851 comment denied.
    assert [e for e in trace if e.get("reason") == "timeout"] == [], trace
    assert any(e.get("leg") == "fts" and e.get("reason") == "ok"
               for e in trace), trace


def test_elevated_timeout_is_default_off(monkeypatch):
    """elevated_timeout_ms=None keeps byte-identical behavior: a fast strategy
    set completes fully under the default 500ms cap."""
    monkeypatch.setattr(
        "tortoise.search_engine.run_fts_query",
        lambda graph, query, entity_type="point", limit=20, timeout_ms=500,
               excluded_statuses=None, keep_numeric=False,
               expansion_terms=None: [("p1", 1.0)],
    )
    monkeypatch.setattr(
        "tortoise.search_engine.run_vector_query",
        lambda graph, query_vec, limit=20, timeout_ms=500, is_embedded=True,
        entity_type="point", vector_index_api=None,
        excluded_statuses=None: [("p2", 0.9)],
    )
    strategies = {"fts": True, "vector": True}

    results = degradation_chain(
        graph=None, query="q", kind=None, query_vec=[0.1, 0.2, 0.3],
        strategies=strategies,
    )
    assert set(results) == {"fts", "vector"}


class _ShutdownRecorder:
    """Records the ``wait`` each leg executor was shut down with (#10893).

    The join decision is the whole change, and it is a BOOLEAN — so it is pinned
    as one instead of being inferred from a wall clock. ``_leg_executor`` calls
    ``ThreadPoolExecutor.shutdown`` on its own instance, so patching the class
    method observes every leg pool this test creates and nothing else.
    """

    def __init__(self, monkeypatch) -> None:
        self.waits: list[bool] = []
        real = concurrent.futures.ThreadPoolExecutor.shutdown
        recorder = self

        def shutdown(executor_self, wait=True, **kwargs):
            recorder.waits.append(wait)
            return real(executor_self, wait=wait, **kwargs)

        monkeypatch.setattr(
            concurrent.futures.ThreadPoolExecutor, "shutdown", shutdown)


def test_the_censored_read_does_not_wait_out_a_straggler(monkeypatch):
    """#10893: the cap bounds the READ's wall clock, not just its patience.

    A leg the collector abandoned at the deadline is CANCELLED — and
    ``cancel()`` cannot stop a thread that has already started, so the worker
    keeps running. The pre-#10893 code then left the ``with
    ThreadPoolExecutor(...)`` block, whose ``__exit__`` joins every worker: the
    read waited out the exact tail it had just declined and threw the rows away
    (measured on the hosted graph: 1.37–1.56 s of leg against a 500 ms read).

    ⛔ TWO PINS, NEITHER OF THEM A WALL-CLOCK MARGIN (#5049/#6842 are the proof
    that a margin cannot carry a verdict here):

    1. **CAUSAL** — the straggler's gate is opened by THIS TEST, and only after
       the read has already returned. With the join the call thread can never
       finish, so the ``join(timeout=…)`` below is a fail-loud guard and the
       assertion is red however slowly the shard runs.
    2. **THE DECISION ITSELF** — ``shutdown`` is recorded, so the executor is
       pinned to ``wait=False`` for a read that abandoned a leg *and* to
       ``wait=True`` for one that abandoned nothing (the control below). A
       helper that hard-coded either value fails one of the two.

    …and the worker is pinned to EXIT once released, so "abandoned" cannot mean
    "leaked".
    """
    release = threading.Event()
    started = threading.Event()
    worker_thread: dict = {}

    def gated_vector(graph, query_vec, limit=20, timeout_ms=DEFAULT_CAP_MS,
                     is_embedded=True, entity_type="point",
                     vector_index_api=None, excluded_statuses=None,
                     leg_trace=None, **kwargs):
        """A leg that cannot finish until THIS TEST opens ``release``."""
        worker_thread["t"] = threading.current_thread()
        started.set()
        assert release.wait(timeout=_GATE_GUARD_S), (
            "the vector gate was never opened — the harness is at fault")
        return [("p2", 0.9)]

    def fast_structural(graph, kind, entity_type="point", limit=20,
                        timeout_ms=DEFAULT_CAP_MS, excluded_statuses=None,
                        leg_trace=None):
        return [("p3", 0.5)]

    monkeypatch.setattr("tortoise.search_engine.run_vector_query",
                        gated_vector)
    monkeypatch.setattr("tortoise.search_engine.run_structural_query",
                        fast_structural)

    shutdowns = _ShutdownRecorder(monkeypatch)
    discarded: list = []
    real_discard = __import__(
        "tortoise.search_engine", fromlist=["x"])._discard_abandoned_leg_outcome

    def _spy(future):
        discarded.append(future)
        return real_discard(future)

    monkeypatch.setattr("tortoise.search_engine._discard_abandoned_leg_outcome",
                        _spy)
    trace: list[dict] = []
    box: dict = {}

    def _read():
        box["results"] = degradation_chain(
            graph=None, query="q", kind="claim", query_vec=[0.1, 0.2, 0.3],
            strategies={"vector": True, "structural": True},
            leg_trace=trace,
        )

    reader = threading.Thread(target=_read, name="censored-read")
    try:
        reader.start()
        assert started.wait(timeout=_GATE_GUARD_S), (
            "the leg never started — the harness is at fault")
        # (1) THE VERDICT: the READ finishes while the worker is still blocked.
        # With an __exit__ join this thread is alive here and the assert below
        # is red — not "slow", IMPOSSIBLE.
        reader.join(timeout=_GATE_GUARD_S / 3)
        assert not reader.is_alive(), (
            "the censored read did not return while a leg was still running — "
            "it joined the straggler it had already declined (the #10893 "
            "latency bug: the caller pays the tail and discards the rows)")
        assert not release.is_set(), (
            "the straggler was released before the read returned — the harness "
            "no longer distinguishes joining from not joining")
        # (2) THE DECISION: this read abandoned a leg, so it must not join.
        assert shutdowns.waits == [False], shutdowns.waits
    finally:
        release.set()
        if reader.is_alive():
            reader.join(timeout=_GATE_GUARD_S)

    # (3) ABANDONED IS NOT LEAKED: the worker exits once it is released.
    worker = worker_thread.get("t")
    assert worker is not None, "the leg never recorded its thread"
    worker.join(timeout=_GATE_GUARD_S)
    assert not worker.is_alive(), (
        "the abandoned worker did not exit after its leg returned — abandoning "
        "the join turned a wait into a leak")
    # …and the RUNNING leg's outcome was handed to the consumer exactly once.
    # ⛔ IDENTITY, not a count: a done future invokes a done-callback INLINE, so
    # attaching to every future — or to only the done ones — satisfies a bare
    # count without ever observing the abandoned leg. Its own rows are what the
    # gated leg returned, and `worker.join()` above guarantees the callback has
    # already fired, so `result(timeout=0)` cannot block.
    assert len(discarded) == 1, discarded
    assert discarded[0].result(timeout=0) == [("p2", 0.9)], (
        "the outcome consumer was handed a future that is NOT the abandoned leg")

    # …and the abandoned leg is recorded as the verdict it is: timeout, not
    # silently absent, and its rows are not in the fused result.
    assert set(box["results"]) == {"structural"}, box["results"]
    assert [e["leg"] for e in trace if e.get("reason") == "timeout"] == ["vector"], trace


def test_a_read_that_abandoned_nothing_still_joins_its_workers(monkeypatch):
    """#10893 control: the ordinary path is UNCHANGED — it still joins.

    ``_leg_executor`` decides ``wait`` from the futures, so a hard-coded
    ``wait=False`` would silently stop reaping healthy pools on every read.
    This is the other half of the pin above: together they make the boolean a
    measurement rather than a constant.
    """
    monkeypatch.setattr(
        "tortoise.search_engine.run_fts_query",
        lambda graph, query, entity_type="point", limit=20, timeout_ms=500,
               excluded_statuses=None, keep_numeric=False,
               expansion_terms=None: [("p1", 1.0)],
    )
    monkeypatch.setattr(
        "tortoise.search_engine.run_vector_query",
        lambda graph, query_vec, limit=20, timeout_ms=500, is_embedded=True,
        entity_type="point", vector_index_api=None,
        excluded_statuses=None: [("p2", 0.9)],
    )

    shutdowns = _ShutdownRecorder(monkeypatch)
    results = degradation_chain(
        graph=None, query="q", kind=None, query_vec=[0.1, 0.2, 0.3],
        strategies={"fts": True, "vector": True},
    )

    assert set(results) == {"fts", "vector"}
    assert shutdowns.waits == [True], shutdowns.waits


def test_a_leg_the_collector_never_saw_is_sealed_not_absent(monkeypatch):
    """#10893/#8450: the collector-failure arm must seal its own unfinished legs.

    Pre-#10893 the ``__exit__`` join incidentally guaranteed that every leg had
    finished by the time the block closed, so a leg left running in the
    collector-failure arm (``as_completed`` itself raising) was silently ABSENT
    from the trace — and absence proves nothing: ``truncation.lost_leg_owners``
    counts the read's unanswered legs from the TRACE, and ``reason="timeout"``
    is not one of ``_ANSWERED_REASONS``, so an absent leg could never mark the
    read ``incomplete`` (``truncation.py``: "Key ABSENCE cannot prove that").

    RED if the sealing is removed: the vector leg then contributes no
    ``timeout`` entry, so ``lost_leg_owners`` has no evidence it never answered.

    ⚠️ ``floored_legs`` is the OTHER half of the same rule, and it is a REAL pin
    (review round 4, P3 — this assertion used to be dead weight: no mutation of
    this diff could redden it). The gated leg records a
    ``BELOW_RELEVANCE_FLOOR`` verdict in its PRIVATE trace BEFORE it blocks, so
    the floor loop would report ``vector`` as FLOORED if it did not skip a leg
    the collector already discarded as ``timed_out``. The assertion below is RED
    when that skip is removed.

    It does NOT claim the seal keeps the search surface off the #4028 TF-IDF
    fallback: a sealed leg is absent from ``floored_legs`` exactly like an
    unsealed one, and both take the fallback. Keeping the two channels apart is
    the TRACE's job, asserted above.
    """
    release = threading.Event()
    started = threading.Event()
    #: The private trace the read handed the gated leg. Probed on the TEST
    #: thread, never asserted inside the worker: a leg's exception is captured on
    #: its Future, retrieved by the read's per-future handler and only logged
    #: ("a leg's failure is not the read's"), so an assert in there cannot fail
    #: this test DIRECTLY — the assertion below is what carries the signal. (The
    #: in-worker assert this replaced was not silent either: it sat BEFORE
    #: ``started.set()``, so its trip surfaced as the harness-fault assertion on
    #: ``started`` — i.e. as "the leg never ran", one cause removed from the real
    #: one. Asserting here names the actual fault.)
    got_private: dict = {}

    def gated_vector(graph, query_vec, limit=20, timeout_ms=DEFAULT_CAP_MS,
                     is_embedded=True, entity_type="point",
                     vector_index_api=None, excluded_statuses=None,
                     leg_trace=None, **kwargs):
        # Record a FLOOR verdict in the leg's PRIVATE trace and THEN block, so
        # ``private["vector"]`` already says "floored" when the read's floor
        # loop runs. That is what makes the ``floored_legs`` assertion below a
        # pin rather than dead weight: with the ``timed_out`` skip removed, the
        # loop reads this entry and reports the leg floored.
        got_private["vector"] = leg_trace
        if leg_trace is not None:
            leg_trace.append({"leg": "vector", "ran": True, "degraded": False,
                              "reason": BELOW_RELEVANCE_FLOOR, "count": 0})
        started.set()
        assert release.wait(timeout=_GATE_GUARD_S), (
            "the vector gate was never opened — the harness is at fault")
        return [("p2", 0.9)]

    def fast_structural(graph, kind, entity_type="point", limit=20,
                        timeout_ms=DEFAULT_CAP_MS, excluded_statuses=None,
                        leg_trace=None):
        return [("p3", 0.5)]

    def broken_as_completed(fs, timeout=None):
        raise RuntimeError("collector failed — the #8450 last-resort arm")

    monkeypatch.setattr("tortoise.search_engine.run_vector_query",
                        gated_vector)
    monkeypatch.setattr("tortoise.search_engine.run_structural_query",
                        fast_structural)
    monkeypatch.setattr("concurrent.futures.as_completed", broken_as_completed)

    trace: list[dict] = []
    floored: set[str] = set()
    try:
        results = degradation_chain(
            graph=None, query="q", kind="claim", query_vec=[0.1, 0.2, 0.3],
            strategies={"vector": True, "structural": True},
            leg_trace=trace, floored_legs=floored,
        )
        assert started.is_set(), "the gated leg never ran — harness fault"
        # The leg the collector never saw finished is SEALED as a timeout, not
        # absent — that is #8450's rule holding on the second arm.
        assert [e["leg"] for e in trace if e.get("reason") == "timeout"] == ["vector"], trace
        # …and a leg the collector DISCARDED as ``timed_out`` is not a floor
        # verdict, however its private trace reads: RED when the floor loop's
        # ``timed_out`` skip is removed (see the docstring).
        assert got_private.get("vector"), (
            "the read handed the leg no private trace — the floor pin below "
            "would be vacuous, so this refuses instead of passing")
        assert "vector" not in floored, floored
        # The leg that HAD finished is still collected.
        assert "structural" in results, results
    finally:
        release.set()
