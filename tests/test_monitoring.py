"""Tests for monitoring — health checks, Prometheus metrics, cost tracking."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tortoise import monitoring

#: Generous wall-clock tolerance (seconds) for the retry-total behavioural test.
#: ``time.sleep`` can OVERSHOOT its duration on a shared/loaded box, so the
#: upper-bound assertion needs SECONDS of headroom — the old version compared
#: against ``PROBE_DB_TOTAL_TIMEOUT`` with only ~40-60ms and did genuinely
#: flake (3.1827s > 3.1s). A flaky guard in a registered CI surface is worse
#: than no guard.
RETRY_TOTAL_TIMING_TOLERANCE_S = 2.0


class FakeSDK:
    """Minimal SDK stub for testing health checks."""
    def __init__(self, db_ok=True, graph_size=42):
        self._db_ok = db_ok
        self._graph_size = graph_size

    def _get_proj(self):
        if not self._db_ok:
            raise RuntimeError("connection refused")
        proj = MagicMock()
        proj.g.query.return_value = MagicMock(result_set=[[1]])
        return proj

    # #11609: `taxonomy()` retired into the orientation container; this stub mirrors
    # the call `monitoring.metrics` actually makes (`graph_overview(section='taxonomy')`).
    def graph_overview(self, section=None, **kwargs):
        return {"Point": self._graph_size, "Event": 0}


class SlowColdStartSDK:
    """A REACHABLE graph whose projection cold-start is slow — the shape of
    the #3143 9,019-entity org: `_get_proj()` pays connect + the version probe
    + `_ensure_indexes()` (~28 round trips, plus an O(graph) index build when
    an index is missing), and the cost scales with graph size, while the
    `RETURN 1` reachability query itself is sub-millisecond."""
    def __init__(self, delay=0.2, graph_size=10):
        self._delay = delay
        self._graph_size = graph_size
        self.query_calls = 0  # proof the reachability query was reached

    def _get_proj(self):
        time.sleep(self._delay)  # cold-start cost, NOT a reachability signal
        proj = MagicMock()

        def _q(*args, **kwargs):
            self.query_calls += 1
            return MagicMock(result_set=[[1]])

        proj.g.query.side_effect = _q
        return proj

    def graph_overview(self, section=None, **kwargs):
        return {"Point": self._graph_size, "Event": 0}


def _counter_value(counter, labels=None):
    """Extract counter value from collect(). labels is {name: value} dict."""
    for m in counter.collect():
        for s in m.samples:
            if s.name.endswith("_total") and not s.name.endswith("_created_total"):
                if labels and not all(s.labels.get(k) == v for k, v in labels.items()):
                    continue
                return s.value
    return 0


@pytest.fixture(autouse=True)
def _restore_sdk_global():
    """Save/restore monitoring._sdk around every test — the metrics tests set
    it directly, and residue would leak a FakeSDK (or None) into any later
    no-arg metrics()/serve_health test in the same pytest process (#2202
    review fix)."""
    previous = monitoring._sdk
    yield
    monitoring._sdk = previous


@pytest.fixture(autouse=True)
def _fresh_probe_worker():
    """#2850: the probe worker is now process-lifetime (one daemon thread)
    instead of one per call. A test that deliberately wedges it (see
    TestProbeDb.test_never_raises_on_hung_connection, whose HungSDK sleeps
    30s) would otherwise make every following probe in the file time out
    while that call is still blocked. Reset the worker to a fresh daemon
    thread per test — the same escape hatch ops uses to recover a wedged
    worker."""
    monitoring._reset_probe_worker()
    yield
    monitoring._reset_probe_worker()


@pytest.fixture(autouse=True)
def _fresh_refusal_window():
    """#12477 review round 3: the refusal window AND its attempt denominator are
    process-global, and now that the verdict is a SHARE (refusals / attempts) a
    leftover sample from one test is a *decided* verdict in the next — the
    listener class started answering 503 on `requests-refused` because an
    earlier class left 9 refusals against 10 attempts behind. Reset for every
    test in the file, not per class: a window that only some classes reset makes
    the suite pass or fail on collection order, which is not a gate.
    """
    monitoring.reset_wait_bound_breach_window()
    yield
    monitoring.reset_wait_bound_breach_window()


@pytest.fixture(autouse=True)
def _fresh_graph_size_worker():
    """#3253 review P2: the DEDICATED graph-size worker is process-lifetime
    too. A test that wedges it (the stalled-taxonomy tests below) would leave
    the ONE slot held, so every later ``graph_size`` count in the file pays
    the full budget and ``graph_size`` stops being measurable — leaking a
    wedged worker into the next test. Drop it per test, the same recovery
    seam ops uses to fix a wedged count without a process restart."""
    monitoring._reset_graph_size_worker()
    yield
    monitoring._reset_graph_size_worker()


class TestProbeDb:
    """probe_db() deep-check (#1384) — never raises, hard-bounded."""

    def test_healthy_shape(self):
        result = monitoring.probe_db(FakeSDK(db_ok=True))
        assert result["ok"] is True
        assert isinstance(result["latency_ms"], (int, float))
        assert result["error"] is None

    def test_degraded_reports_error(self):
        result = monitoring.probe_db(FakeSDK(db_ok=False))
        assert result["ok"] is False
        assert "connection refused" in result["error"]
        assert isinstance(result["latency_ms"], (int, float))

    def test_non_connect_error_not_retried(self):
        """#1565: a non-connection failure (arbitrary RuntimeError here) is
        NOT a transient connect race — probe once, report degraded, never
        retry (the retry exists ONLY for the connect-refused class)."""
        calls = {"n": 0}

        class BoomSDK:
            def _get_proj(self):
                calls["n"] += 1
                raise RuntimeError("connection refused")

        result = monitoring.probe_db(BoomSDK())
        assert result["ok"] is False
        assert calls["n"] == 1
        assert "connection refused" in result["error"]

    def test_transient_connect_error_retries_once_and_recovers(self):
        """#1565: ONE retry on a transient ConnectionError (server-startup
        race under parallel load) must NOT flip /health to degraded — the
        retry succeeds once the server answers."""
        import redis.exceptions as redis_exc

        calls = {"n": 0}

        class FlakySDK:
            def _get_proj(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise redis_exc.ConnectionError("transient connect refused")
                proj = MagicMock()
                proj.g.query.return_value = MagicMock(result_set=[[1]])
                return proj

        result = monitoring.probe_db(FlakySDK())
        assert result["ok"] is True
        assert calls["n"] == 2
        assert result["error"] is None

    def test_persistent_connect_error_stays_degraded_after_retry(self):
        """#1565: a PERSISTENT connect failure (real outage — NXDOMAIN,
        stopped FalkorDB) must still report degraded after the single retry:
        the retry never masks an outage."""
        import redis.exceptions as redis_exc

        calls = {"n": 0}

        class DeadSDK:
            def _get_proj(self):
                calls["n"] += 1
                raise redis_exc.ConnectionError("NXDOMAIN")

        result = monitoring.probe_db(DeadSDK())
        assert result["ok"] is False
        assert calls["n"] == 2  # retried once, then still degraded
        assert "NXDOMAIN" in result["error"]

    def test_retry_rides_the_single_combined_deadline(self, monkeypatch):
        """#2988/#3143: the COMBINED (platform) shape's real ceiling is ONE
        ``PROBE_TIMEOUT`` deadline — the #1565 retry rides the REMAINDER of it,
        it does not take a second attempt bound. ``PROBE_DB_TOTAL_TIMEOUT``
        (2 x ``PROBE_TIMEOUT`` + the retry delay) is retained only as the LOOSE
        outer-alignment figure coordinators are sized above.

        This test used to assert the wall clock against that loose figure
        (~0.95s at the patched sizes) — a bound the call cannot reach (~0.25s),
        so it no longer guarded what it claimed. It now guards the REAL
        structure: (a) a spy pins the retry's ``timeout`` at the REMAINDER —
        strictly below the single bound — which is exactly what a "fresh
        second bound" regression would break, and (b) the wall-clock backstop
        is the single combined deadline. The SHIPPED ``PROBE_DB_TOTAL_TIMEOUT``
        formula is pinned separately, as the alignment figure.

        Determinism over the knife-edge: the per-attempt bound and the retry
        delay are MONKEYPATCHED DOWN so the measured total is small, and the
        SDK fails well INSIDE the attempt bound so nothing races the worker's
        own timeout. ``time.sleep`` can overshoot but never undershoot,
        so the LOWER bound is safe; the UPPER backstop carries a generous NAMED
        tolerance.

        WHY THE BOUND IS SECONDS AND NOT 0.4s. The headroom was sized against
        the SLEEP, and the sleep is not the term that reddens this test. The
        attempt runs on the process-lifetime ``_probe_worker()`` daemon, and its
        RESET-per-test fixture (``_fresh_probe_worker``) means the first phase of
        every test starts a NEW thread: the caller's ``future.result(timeout=…)``
        clock then covers THREAD CREATION + first pickup + the work, and a
        loaded CI runner can lose that race without the DB ever being slow.
        Measured on ``test-slow (e)`` at run 41777020878: 0.05s of work under a
        0.4s bound still timed out, ``calls['n']`` stayed 1, and "the transient
        retry did not happen" reddened a HEALTHY probe — 8x headroom over the
        sleep, and ZERO over the unbounded scheduling term. So the deadline here
        is sized for the unbounded term (≈100x the work, ~5s), which costs
        nothing on a healthy run: the test still takes work+delay per attempt and
        only a genuinely red one pays the bound. The structural assertions above
        are what bound the retry budget; the wall clock is a backstop.
        """
        import time

        import redis.exceptions as redis_exc

        # Shipped constants, captured BEFORE the patch — the drift guard at the
        # end pins these, so shrinking them for the behavioural run cannot hide
        # a drift in the shipped formula.
        shipped_timeout = monitoring.PROBE_TIMEOUT
        shipped_delay = monitoring.PROBE_RETRY_DELAY
        shipped_total = monitoring.PROBE_DB_TOTAL_TIMEOUT

        attempt_bound = 5.0
        retry_delay = 0.15
        # 100x headroom under ``attempt_bound``, and the headroom is deliberately
        # NOT the thing under test — SCHEDULING is. This was 0.3 (100ms of slack,
        # "measured 45% failure under load"), then 0.05 (8x over the sleep), and
        # both still assumed the deadline clock starts with a warm worker on an
        # idle core. It does not: see the docstring's 0.4s CI measurement. What
        # the attempt must prove is that a TRANSIENT failure is retried, so the
        # work stays trivial (it must fit inside the bound with room for the
        # scheduler to be late) and the bound absorbs the lateness.
        per_attempt_work = 0.05
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", attempt_bound)
        monkeypatch.setattr(monitoring, "PROBE_RETRY_DELAY", retry_delay)
        # The COMBINED shape's real ceiling: the retry rides the remainder of
        # this ONE deadline — NOT `2 x attempt_bound + retry_delay`.
        combined_deadline = attempt_bound

        calls = {"n": 0}
        # Spy on the seam the retry budget crosses WITHOUT replacing the real
        # implementation (the run stays behavioural).
        seen: list[tuple] = []
        real_probe_once = monitoring._probe_once

        def spy_probe_once(sdk, timeout=None, setup_timeout=None):
            seen.append((timeout, setup_timeout))
            return real_probe_once(sdk, timeout=timeout,
                                   setup_timeout=setup_timeout)

        monkeypatch.setattr(monitoring, "_probe_once", spy_probe_once)

        class SlowTransientSDK:
            def _get_proj(self):
                calls["n"] += 1
                # Fail transiently well INSIDE the per-attempt bound, so the
                # elapsed time really is two attempts plus the delay rather
                # than a same-tick error or a worker timeout.
                time.sleep(per_attempt_work)
                raise redis_exc.ConnectionError("transient connect refused")

        start = time.monotonic()
        result = monitoring.probe_db(SlowTransientSDK())
        elapsed = time.monotonic() - start

        assert calls["n"] == 2, "the transient retry did not happen"
        assert result["ok"] is False
        # STRUCTURAL guard: attempt 1 is the combined shape (no explicit
        # allowance), and the retry is handed the REMAINDER — strictly less
        # than the one deadline, because the first attempt and the delay were
        # spent out of it. A regression that gave the retry a FRESH bound
        # (``attempt_bound``) or the whole total would pin ``seen[1][0]`` at
        # ``attempt_bound`` and fail here; the wall clock cannot see it, because
        # each attempt fails in ~50ms.
        assert seen[0] == (None, None), seen[0]
        assert seen[1][1] is None, seen[1]  # the retry stays in COMBINED shape
        assert 0 < seen[1][0] < combined_deadline, seen[1][0]
        # SAFE lower bound: both attempts' work plus the inter-attempt delay
        # really elapsed, so this run exercises the retry path.
        assert elapsed >= 2 * per_attempt_work + retry_delay, (
            f"probe_db returned in {elapsed:.3f}s — below two attempts "
            f"({per_attempt_work}s each) plus the {retry_delay}s delay, so this "
            "measurement is not exercising the retry path"
        )
        # UPPER backstop (generous NAMED tolerance): the call must stay inside
        # its ONE combined deadline. The retry-budget structure is pinned by the
        # structural assertions above, not by this clock.
        assert elapsed <= combined_deadline + RETRY_TOTAL_TIMING_TOLERANCE_S, (
            f"probe_db took {elapsed:.3f}s — above the single combined deadline "
            f"({combined_deadline}s) plus the "
            f"{RETRY_TOTAL_TIMING_TOLERANCE_S}s tolerance"
        )
        # Drift guard, NOT a bound: the SHIPPED alignment figure must stay
        # exactly two attempt bounds plus one retry delay.
        assert shipped_total == 2 * shipped_timeout + shipped_delay, (
            "PROBE_DB_TOTAL_TIMEOUT drifted from the alignment structure it "
            "describes (2 x PROBE_TIMEOUT + PROBE_RETRY_DELAY)"
        )

    def test_never_raises_on_hung_connection(self, monkeypatch):
        """A dead socket must not hang the handler — the worker thread is
        abandoned after the hard timeout and the probe returns degraded.
        #1565: a TIMEOUT is never retried (a hung DB would just hang again)
        — exactly one probe attempt, then degraded."""
        import time

        calls = {"n": 0}

        class HungSDK:
            def _get_proj(self):
                calls["n"] += 1
                time.sleep(30)  # simulates a blocked connect on a dead URI
                raise AssertionError("should never get here")

        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        result = monitoring.probe_db(HungSDK())
        assert result["ok"] is False
        assert calls["n"] == 1  # timeout → no retry
        assert "timeout" in result["error"]
        assert result["latency_ms"] < 2000

    def test_malformed_sdk_never_raises(self):
        """#3143 review: keep the never-raise contract for a malformed SDK.
        The `_get_proj`/`proj.g` lookups run in the WORKER, so an
        AttributeError is a classified degraded result — never an exception on
        the caller thread (which would crash /health's handler)."""
        class NoProjAttr:
            pass

        result = monitoring.probe_db(NoProjAttr())
        assert result["ok"] is False
        assert "_get_proj" in result["error"]

        class NoneProj:
            def _get_proj(self):
                return None

        result = monitoring.probe_db(NoneProj())
        assert result["ok"] is False
        assert "attribute" in result["error"]

        class ProjWithoutGraph:
            def _get_proj(self):
                return object()

        result = monitoring.probe_db(ProjWithoutGraph())
        assert result["ok"] is False
        assert "attribute" in result["error"]

    def test_setup_raising_a_bare_timeout_never_reports_an_empty_error(
            self, monkeypatch):
        """#3143 review P2: on py3.12 ``concurrent.futures.TimeoutError`` IS
        ``builtins.TimeoutError``, so a callable that RAISES one (a bare
        ``TimeoutError()`` / ``socket.timeout`` from inside ``_get_proj``) is
        re-raised out of ``Future.result`` and caught by the same handler as a
        genuine phase overrun. ``setup.done()`` is True for BOTH causes, and
        ``str(bare_timeout)`` is EMPTY — so pre-fix the probe returned
        ``error=''`` (rendered as a bare 'unreachable' by /health) instead of
        the synthesized setup message.
        """
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.5)

        class BareTimeoutSDK:
            def _get_proj(self):
                raise TimeoutError()  # str() == ""

        calls = {"n": 0}

        class MessagedTimeoutSDK:
            def _get_proj(self):
                calls["n"] += 1
                raise TimeoutError("timed out")

        # A bare timeout falls back to the synthesized setup message — never
        # an empty string.
        bare = monitoring.probe_db(BareTimeoutSDK())
        assert bare["ok"] is False
        assert bare["error"] == "probe setup timeout after 0.5s", bare
        # #3683: the CALLABLE raised, so the probe has an observation — the
        # synthesized spelling must NOT also decide the status (a message-less
        # raised timeout and a messaged one are the same phase fact).
        assert bare["observed"] is True, bare
        # A timeout WITH its own message keeps it (more informative).
        messaged = monitoring.probe_db(MessagedTimeoutSDK())
        assert messaged["ok"] is False
        assert "timed out" in messaged["error"], messaged
        assert messaged["observed"] is True, messaged
        # A TimeoutError is never retried (a hung DB stays hung).
        assert calls["n"] == 1, calls

    def test_default_budget_is_shared_across_the_two_phases(self, monkeypatch):
        """#3143 review: with NO explicit setup allowance (the /health shape)
        the cold-start and the query SHARE PROBE_TIMEOUT — the caller's total
        wait stays inside the pre-#3143 single bound (#1384), never 2x it.

        Asserts the QUERY's own dwell (the remaining budget), not a raw wall
        clock: shared → ~0.8s inside the query; a per-phase budget (the
        regression) → the full timeout. Wider margin than a total-elapsed
        assertion, which the repo has been burned by under parallel load
        (#1565 flake history).
        """
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 3.0)
        calls = {"query": 0}
        entered = {}

        class SlowSetupSlowQuery:
            def _get_proj(self):
                time.sleep(2.2)  # succeeds, but eats most of the budget
                proj = MagicMock()

                def _q(*args, **kwargs):
                    calls["query"] += 1
                    entered["t"] = time.monotonic()
                    time.sleep(5.0)  # would blow the remaining budget
                    return MagicMock(result_set=[[1]])

                proj.g.query.side_effect = _q
                return proj

        result = monitoring.probe_db(SlowSetupSlowQuery())
        returned = time.monotonic()
        assert calls["query"] == 1  # setup succeeded → phase 2 was reached
        assert result["ok"] is False
        assert "timeout" in result["error"]
        # Shared budget → the query may spend only the ~0.8s left; a per-phase
        # budget would let it run the full 3.0s.
        dwell = returned - entered["t"]
        assert dwell < 2.0, f"query was given a fresh budget, not the remainder: {dwell:.2f}s"

    def test_transient_retry_is_bounded_by_the_same_deadline(self, monkeypatch):
        """#3143 review: the #1565 retry must NOT re-arm a fresh cold-start
        allowance. The documented bound is ONE deadline of
        ``setup_timeout + PROBE_TIMEOUT`` for the whole call (retry included).

        Deterministic: an INJECTED clock makes attempt 1 consume exactly 2.5s
        of the 3.0s deadline, so the retry budget must be exactly 0.5s. Without
        that consumption a regression handing the retry a fresh
        ``attempt_timeout`` (1.0s) or the whole ``total_budget`` (3.0s) would
        satisfy any loose range — the exact defect this test exists to catch.
        (No real sleeps: a wall-clock version left only ~0.5s of scheduling
        slack and could flake on a loaded runner.)
        """
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 1.0)
        monkeypatch.setattr(monitoring, "PROBE_RETRY_DELAY", 0.0)
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))
        seen = []

        def fake_probe_once(sdk, timeout=None, setup_timeout=None):
            seen.append((timeout, setup_timeout))
            if len(seen) == 1:
                clock.t += 2.5  # the attempt consumed its deadline
            return False, "transient", True, True

        monkeypatch.setattr(monitoring, "_probe_once", fake_probe_once)
        result = monitoring.probe_db(object(), setup_timeout=2.0)
        assert result["ok"] is False
        assert len(seen) == 2  # retried once
        assert seen[0] == (None, 2.0)  # explicit allowance on attempt 1
        # Retry rides the remaining deadline in COMBINED shape — never a second
        # 2s cold-start allowance (which would double the documented bound).
        assert seen[1][1] is None
        # 3.0s deadline − 2.5s consumed → 0.5s. A fresh 1.0s or 3.0s allowance
        # would fail this.
        assert seen[1][0] == pytest.approx(0.5), seen[1][0]

    @pytest.mark.parametrize("overrun", [1.0, 1.2])
    def test_exhausted_deadline_never_retries(self, monkeypatch, overrun):
        """#3143 review: when attempt 1 already spent the whole deadline the
        retry must NOT fire. A negative OR ZERO remainder would otherwise be
        passed as the worker timeout, replacing the REAL transient error with
        a bogus synthesized 'probe setup timeout after <non-positive>s'. The
        ``overrun=1.0`` case pins the exact-deadline boundary (``>`` must not
        be ``>=``)."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 1.0)
        monkeypatch.setattr(monitoring, "PROBE_RETRY_DELAY", 0.0)
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))
        seen = []

        def fake_probe_once(sdk, timeout=None, setup_timeout=None):
            seen.append((timeout, setup_timeout))
            clock.t += overrun  # 1.0 = exactly the deadline, 1.2 = overrun
            return False, "connection refused", True, True

        monkeypatch.setattr(monitoring, "_probe_once", fake_probe_once)
        result = monitoring.probe_db(object(), setup_timeout=0.0)
        assert len(seen) == 1, seen  # no retry past the deadline
        assert result["ok"] is False
        assert result["error"] == "connection refused"  # the real error, not a fake timeout

    def test_retry_short_budget_never_masks_the_real_error(self, monkeypatch):
        """#3143 review: the ``remaining > 0`` guard does NOT cover the
        window ``0 < remaining < cold-start``. There the retry still fires,
        cannot redo the cold-start, and its synthesized setup timeout used to
        OVERWRITE the real transient error — so ``/health`` reported a clock
        artifact ("probe setup timeout after 0.01s") instead of the outage
        cause, and abandoned a second worker thread for nothing."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 1.5)
        monkeypatch.setattr(monitoring, "PROBE_RETRY_DELAY", 0.1)
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))
        seen = []

        def fake_probe_once(sdk, timeout=None, setup_timeout=None):
            seen.append((timeout, setup_timeout))
            if len(seen) == 1:
                clock.t += 1.39  # transient failure LATE in the shared budget
                return False, "NXDOMAIN / connection refused", True, True
            # The remainder (~0.01s) is far below the cold-start it must redo.
            return False, f"probe setup timeout after {timeout}s", False, False

        monkeypatch.setattr(monitoring, "_probe_once", fake_probe_once)
        result = monitoring.probe_db(object())
        assert len(seen) == 2, seen  # the retry did fire...
        assert seen[1][0] == pytest.approx(0.01), seen[1]  # ...on the remainder
        assert result["ok"] is False
        # ...but its inconclusive setup timeout must not mask the real cause.
        assert result["error"] == "NXDOMAIN / connection refused", result["error"]


class TestProbeDbBoundedAcquisition:
    """#3446 — the SDK-acquisition phase is BOUNDED by ``probe_db(acquire=…)``.

    The defect this closes: the acquisition ran on the coordinator's own
    thread with nothing bounding it, so the outer coordinator bound — which is
    DERIVED by summing an inner budget that includes
    ``PROBE_SDK_ACQUISITION_BUDGET`` — mixed one enforced term with one
    unenforced one. An inequality can only be PROVEN above a sum of deadlines
    the code actually imposes, so the constant was nominal and the derivation
    was "best-effort alignment".

    These tests are the enforcement, not the arithmetic: a deadline that
    nothing observes is exactly the property that re-stales.
    """

    def test_acquisition_phase_is_abandoned_at_its_own_budget(self, monkeypatch):
        """An acquisition that overruns is REPORTED at its budget.

        LOAD-BEARING (mutation: call ``_acquire_on_probe_worker`` with
        ``budget=None``, or drop the ``timeout=`` from ``future.result``): the
        wait becomes the acquisition's own duration, so ``probe_db`` returns
        the stub probe's verdict after ~1.0s instead of the acquisition-phase
        timeout at ~0.05s — both assertions below red.

        The acquire callable sleeps well inside the (patched) budget's
        overshoot tolerance rather than racing it: ``time.sleep`` can
        overshoot but never undershoot, so the UPPER backstop is what proves
        the wait was abandoned early, and the message pins WHICH phase
        reported.
        """
        budget = 0.05
        monkeypatch.setattr(monitoring, "PROBE_SDK_ACQUISITION_BUDGET", budget)
        acquired = {"n": 0}

        def slow_acquire():
            acquired["n"] += 1
            time.sleep(1.0)  # 20x the budget: unmistakably past the deadline
            return FakeSDK(db_ok=True)

        start = time.monotonic()
        result = monitoring.probe_db(acquire=slow_acquire)
        elapsed = time.monotonic() - start

        assert acquired["n"] == 1, "the acquisition phase did not run"
        assert result["ok"] is False, result
        assert result["error"] == (f"probe sdk acquisition timeout after {budget}s"), (
            f"the acquisition phase must report ITS OWN spelling — got "
            f"{result['error']!r}. A phase that reports another phase's error "
            "makes the fault unattributable (#3446)"
        )
        assert elapsed < 0.5, (
            f"probe_db waited {elapsed:.3f}s for an acquisition bounded at "
            f"{budget}s — the phase deadline is NOMINAL, not enforced, and the "
            "outer bound's derivation is unsound again"
        )

    def test_observed_distinguishes_a_raised_acquisition_from_an_answer_less_one(
            self, monkeypatch):
        """#3683: a callable that RAISED is observed; an answer-less phase is not.

        The acquisition callable raising a ``TimeoutError`` is the case a
        merge nearly lost: on py3.12 ``concurrent.futures.TimeoutError`` IS
        ``builtins.TimeoutError``, so ``_acquire_on_probe_worker``'s ``except``
        arm catches the callable's OWN raise. It must classify that as a
        callable that RAISED (``observed=True``, #3683) and NOT conflate it
        with a saturated-backlog refusal (``observed=False``). A budget overrun
        and a queue wait are answer-less and unobserved.

        LOAD-BEARING (mutation: return a fixed ``False`` for the acquire_error
        arm, or drop the ``not isinstance(exc, _WorkerBacklogFull)`` test in
        the helper): the raised arm below reports ``observed=False`` and reds.
        """
        budget = 0.05
        monkeypatch.setattr(monitoring, "PROBE_SDK_ACQUISITION_BUDGET", budget)

        def raising_timeout():
            raise TimeoutError("socket connect timed out")

        raised = monitoring.probe_db(acquire=raising_timeout)
        assert raised["ok"] is False, raised
        assert raised["observed"] is True, (
            "an acquisition callable that RAISED produced an answer and must be "
            f"observed=True (#3683) — got {raised!r}"
        )
        assert raised["error"] == "socket connect timed out", raised

        def too_slow():
            time.sleep(1.0)
            return FakeSDK(db_ok=True)

        timed_out = monitoring.probe_db(acquire=too_slow)
        assert timed_out["ok"] is False, timed_out
        assert timed_out["observed"] is False, (
            "an acquisition that exhausted its budget produced NO answer and "
            f"must be observed=False — got {timed_out!r}"
        )

    def test_acquisition_runs_on_the_shared_probe_worker(self):
        """The phase runs on the probe worker, NOT the caller's thread.

        That is what bounds it: the worker is the same process-lifetime daemon
        ``_probe_once`` submits its two phases to, so a hung acquisition is
        abandoned rather than leaked as a thread per probe (#2850).

        LOAD-BEARING (mutation: acquire inline — call the callable on the
        caller's thread instead of submitting it): the recorded thread name
        becomes the caller's and this reds.
        """
        seen: dict = {}

        def acquiring():
            seen["thread"] = threading.current_thread().name
            return FakeSDK(db_ok=True)

        result = monitoring.probe_db(acquire=acquiring)
        assert result["ok"] is True, result
        assert seen["thread"].startswith("tortoise-probe-worker"), (
            f"the acquisition ran on {seen['thread']!r} — an acquisition that "
            "does not run on the bounded probe worker has no enforced deadline "
            "(#3446)"
        )

    def test_acquisition_is_one_phase_even_when_the_probe_retries(self):
        """The #1565 retry must NOT re-acquire the SDK.

        ``probe_db`` retries the PROBE on a transient connect failure; the SDK
        handle is a phase of its own and must be acquired exactly once, or a
        flapping DB pays the acquisition cost twice inside a deadline sized for
        one of each phase.

        LOAD-BEARING (mutation: re-run the acquisition before the retry —
        ``sdk = _acquire_on_probe_worker(acquire, …)[0]`` added just above the
        ``_probe_once(sdk, timeout=remaining, …)`` call): ``calls['acquire']``
        becomes 2 and this reds.
        """
        calls = {"acquire": 0, "probe": 0}

        def acquiring():
            calls["acquire"] += 1
            return TransientOnceSDK(calls)

        result = monitoring.probe_db(acquire=acquiring)
        assert result["ok"] is True, result
        assert calls["acquire"] == 1, (
            f"the SDK was acquired {calls['acquire']} times — the retry must ride "
            "the SAME handle, not re-pay the acquisition phase (#3446)"
        )
        assert calls["probe"] == 2, "the transient retry did not happen"

    def test_raising_acquisition_never_escapes(self):
        """A raising acquisition callable is classified, not propagated.

        ``probe_db``'s contract for the DB path is NEVER raise — /health must
        degrade rather than 500 (#1384).

        LOAD-BEARING (mutation: drop the ``except Exception`` around
        ``_acquire_on_probe_worker``): the RuntimeError escapes and this reds.
        """
        def broken():
            raise RuntimeError("no handle for you")

        result = monitoring.probe_db(acquire=broken)
        assert result["ok"] is False
        assert result["error"] == "no handle for you", result

    def test_refused_submission_reports_the_workers_own_message(self, monkeypatch):
        """A saturated backlog is NOT a phase timeout.

        ``_WorkerBacklogFull`` IS a ``concurrent.futures.TimeoutError`` on
        py3.12, so the deadline handler catches it; ``future.done()`` is what
        tells the two apart. The worker's own message must survive, or the
        remedy for a wedged worker reads as "the acquisition was slow".

        LOAD-BEARING (mutation: drop the ``if future.done()`` branch): the
        message becomes the synthesized acquisition timeout and this reds.
        The ``observed`` assertion below is the OTHER half of the
        ``not isinstance(exc, _WorkerBacklogFull)`` discrimination: a refusal
        is answer-less, so a mutation that returns a constant True there
        mislabels it an observed failure and reds (mutation-verified — the
        whole file otherwise stays green under that simplification).
        """
        def refusing(_fn):
            future: concurrent.futures.Future = concurrent.futures.Future()
            future.set_exception(monitoring._WorkerBacklogFull(
                "tortoise-probe-worker backlog full (32) — worker wedged"))
            return future

        monkeypatch.setattr(monitoring, "_probe_worker",
                            lambda: SimpleNamespace(submit=refusing))
        result = monitoring.probe_db(acquire=lambda: FakeSDK())
        assert result["ok"] is False
        assert "backlog full" in result["error"], result
        assert "acquisition timeout" not in result["error"], result
        assert result["observed"] is False, (
            f"a refused (never-started) acquisition produced NO answer and must "
            f"be observed=False (#3683) — got {result!r}"
        )

    def test_a_landed_acquisition_is_read_from_the_future_not_the_wait(
            self, monkeypatch):
        """#11962 review — the message and the ``observed`` bit come from the FUTURE.

        Same ``done()`` window as ``_bounded_graph_size``'s: the budget expires
        first and the worker completes before the arm reads ``done()``, so an
        arm that reports the CAUGHT ``exc`` reports the BOUND. Then a store's own
        ``TimeoutError`` is presented as the synthesized phase timeout the
        comment three lines above it forbids — and a REFUSED submission
        (``_WorkerBacklogFull``, whose exception the caught one is not) reads as
        ``observed=True``: an answer the pool never produced (#3683).

        RED on the pre-fix code: both messages are the synthesized
        ``probe sdk acquisition timeout after …`` and both ``observed`` bits are
        ``True``.
        """
        class _LandedAfterTheWaitExpired:
            def __init__(self, exc):
                self._exc = exc

            def result(self, timeout=None):
                raise concurrent.futures.TimeoutError()  # the BUDGET's expiry

            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return self._exc

        def _landed(exc):
            monkeypatch.setattr(
                monitoring, "_probe_worker",
                lambda: SimpleNamespace(
                    submit=lambda fn: _LandedAfterTheWaitExpired(exc)))
            return monitoring.probe_db(acquire=lambda: FakeSDK())

        raised = _landed(TimeoutError("socket connect timed out"))
        assert raised["ok"] is False, raised
        assert raised["error"] == "socket connect timed out", (
            f"the acquisition's OWN message was replaced by {raised['error']!r} "
            "— the arm reported the expired WAIT instead of the future's outcome")
        assert raised["observed"] is True, raised

        refused = _landed(monitoring._WorkerBacklogFull(
            "tortoise-probe-worker backlog full (32) — worker wedged"))
        assert refused["ok"] is False, refused
        assert "backlog full" in refused["error"], refused
        assert refused["observed"] is False, (
            "a REFUSED submission that landed after the wait expired produced "
            f"NO answer and must be observed=False (#3683) — got {refused!r}"
        )

    def test_a_landed_acquisition_is_returned_not_reported_as_an_overrun(
            self, monkeypatch):
        """#11962 review — the SUCCESS half of that same ``done()`` window.

        The sibling row pins the failure half (a landed error keeps its own
        message and its ``observed`` bit, because both are read from the FUTURE).
        When the acquisition SUCCEEDED inside the window, ``future.exception()``
        is None, and an arm that handles only the failure case has no answer to
        hand over: the handle is discarded and the phase is reported as a FAILURE,
        so the probe never runs against a handle that WAS built. (WHICH failure
        depends on how the arm degrades — an ``observed`` one claiming the string
        ``'None'``, or the answer-less QUEUED spelling; both are enumerated
        below, and "answer-less" here always means ``observed=False``.) Called
        directly rather than through ``probe_db`` so the row asserts this arm's
        answer and not the plumbing after it.

        RED with the success branch disabled (measured, both shapes of the
        mutant): the arm can then only report a FAILURE about a handle that
        exists — ``(None, 'None', True)`` when it falls through to the failure
        return (``str(None)`` is truthy, so the synthesized spelling never
        replaces it), or the QUEUED spelling with ``observed=False`` when the
        block is skipped and the never-set ``started`` event decides. This row
        asserts ``error is None``, which both shapes red. On the PRE-FIX tree (the
        arm read the caught ``e``) the same window spells
        ``… acquisition timeout after 2.0s`` with ``observed=True``: one window,
        three answers, none of them the handle's.
        """
        class _LandedSuccessAfterTheWaitExpired:
            """The ``done()`` window, with a successful outcome."""

            def result(self, timeout=None):
                if timeout is not None:
                    raise concurrent.futures.TimeoutError()  # the BUDGET's expiry
                return FakeSDK()

            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return None

        monkeypatch.setattr(
            monitoring, "_probe_worker",
            lambda: SimpleNamespace(
                submit=lambda fn: _LandedSuccessAfterTheWaitExpired()))

        value, error, observed = monitoring._acquire_on_probe_worker(
            lambda: FakeSDK(), monitoring.PROBE_SDK_ACQUISITION_BUDGET)
        assert error is None, error
        assert observed is True, observed
        assert isinstance(value, FakeSDK), value

    def test_ambiguous_phase_ownership_is_rejected(self):
        """Passing BOTH an sdk and an acquire callable is a CALL error.

        The phase needs exactly one owner; silently preferring one would leave
        the other's cost unbounded while looking handled.

        LOAD-BEARING (mutation: replace the ``if sdk is not None: raise`` guard
        with ``pass``): the ambiguity is silently resolved and this reds.
        """
        with pytest.raises(ValueError):
            monitoring.probe_db(FakeSDK(), acquire=lambda: FakeSDK())
        with pytest.raises(ValueError):
            monitoring.probe_db()

    def test_slow_but_in_budget_acquisition_does_not_eat_the_retry_window(
            self, monkeypatch):
        """The acquisition's OWN deadline must not be charged to the probe's.

        #3446 review (reproduced): ``start`` was taken BEFORE the acquisition,
        so ``remaining = total_budget - elapsed - PROBE_RETRY_DELAY`` subtracted
        the acquisition's duration from a budget that does not include it. For
        the platform shape ``total_budget`` is ``PROBE_TIMEOUT`` (1.5s) while
        the acquisition's budget is 2.0s, so an acquisition slower than
        ``PROBE_TIMEOUT - PROBE_RETRY_DELAY`` (1.4s) SUPPRESSED the #1565
        transient retry and reported a reachable graph degraded — a
        false-degrade, and the exact cold-embedded-acquisition scenario the
        retry exists for.

        BOTH deadlines this test races are PATCHED UP, and the reason is the
        same for each: an absolute figure that leaves a phase ~1.4s of room is
        a coin flip on a saturated runner. The acquisition keeps >=2s of
        overshoot headroom against its own deadline; the RETRY keeps
        ``budget - PROBE_RETRY_DELAY`` (3.9s here, 2.8x the shipped 1.4s),
        because its two phases queue on the SAME single-slot probe worker every
        other probe in the process uses (#3683). The retry window is the half
        this test originally left thin, and it is the half that red-ed:
        ``test-slow (b)`` at ``5fc0b5f38a`` failed this row with
        ``{'ok': False, 'observed': True, 'latency_ms': 1776.7, 'error':
        'transient connect refused'}`` — the dict shape the "retry's setup timed
        out, keep the first error" arm produces, and ``latency_ms`` ~ the whole
        consumed retry window is what PINS it to that arm: the no-retry arm
        (``remaining <= 0``, the mutant below) reports the same keys but a
        near-zero ``latency_ms`` and a probe count of 1, so the reading, not the
        shape, discriminates them — on a
        head that does not touch this file (#9431). The property under test is
        that the acquisition consumes nearly ALL of the total budget, never any
        absolute duration, so raising the budget and the sleep together keeps
        the invariant and drops the race.

        LOAD-BEARING (mutation: measure ``remaining`` from ``start`` again
        instead of ``probe_start``): the retry never happens, ``ok`` is False
        and this reds.
        """
        calls = {"acquire": 0, "probe": 0}
        # 50ms INSIDE the window the bug conflated, so the pre-fix remainder is
        # negative BY CONSTRUCTION — ``time.sleep`` can only OVERSHOOT, so the
        # measured elapsed is always >= ``slow``.
        budget = 4.0
        slow = 3.95
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", budget)
        # Derived from the constants, not hand-typed: this is the window the
        # bug conflated.
        conflated = monitoring.PROBE_TIMEOUT - monitoring.PROBE_RETRY_DELAY
        assert slow > conflated, (
            f"this test only means something if the slow acquisition ({slow}s) "
            f"exceeds the probe's own remaining window ({conflated}s)"
        )
        monkeypatch.setattr(
            monitoring, "PROBE_SDK_ACQUISITION_BUDGET", slow + 2.0 + 0.05)
        assert slow < monitoring.PROBE_SDK_ACQUISITION_BUDGET - 2.0, (
            "keep >=2s of overshoot headroom against the acquisition deadline, "
            "or sleep jitter on a loaded box reds this test spuriously"
        )
        # A leftover abandoned acquisition from an earlier test in this class
        # must not share the single slot with ours.
        monitoring._reset_probe_worker()

        def slow_acquire():
            calls["acquire"] += 1
            time.sleep(slow)
            return TransientOnceSDK(calls)

        result = monitoring.probe_db(acquire=slow_acquire)

        assert calls["acquire"] == 1
        assert calls["probe"] == 2, (
            "the transient retry did NOT happen — a slow-but-in-budget "
            "acquisition consumed the probe's retry window, so a reachable "
            "graph is reported degraded (#3446 review)"
        )
        assert result["ok"] is True, result

    def test_acquisition_failure_reports_the_historical_zero_latency(self):
        """An acquisition failure reports ``latency_ms: 0.0``, as before #3446.

        Both coordinators returned a FIXED ``{"ok": False, "latency_ms": 0.0,
        "error": …}`` for an acquisition failure before the phase moved inside
        ``probe_db``. The field means "probe latency", and the probe never
        reached the DB — reporting the acquisition's own elapsed time is a
        silent contract change for every downstream reader of the shape.

        LOAD-BEARING (mutation: return ``round((time.monotonic() - start) *
        1000, 1)`` on the two acquisition-failure returns): the raising case
        reds on the ``== 0.0`` assertion below.
        """

        def broken():
            time.sleep(0.02)  # ensure any elapsed-time reading is non-zero
            raise RuntimeError("no handle for you")

        raised = monitoring.probe_db(acquire=broken)
        assert raised["ok"] is False
        assert raised["latency_ms"] == 0.0, (
            f"an acquisition failure reported latency_ms={raised['latency_ms']} "
            "— the pre-#3446 contract (and the field's meaning) is 0.0 because "
            "the probe never reached the DB"
        )

        def too_slow():
            time.sleep(1.0)
            return FakeSDK(db_ok=True)

        debug = monitoring.PROBE_SDK_ACQUISITION_BUDGET
        try:
            monitoring.PROBE_SDK_ACQUISITION_BUDGET = 0.05
            timed_out = monitoring.probe_db(acquire=too_slow)
        finally:
            monitoring.PROBE_SDK_ACQUISITION_BUDGET = debug
        assert timed_out["ok"] is False
        assert timed_out["latency_ms"] == 0.0, timed_out

    def test_latency_ms_excludes_the_acquisition_phase(self):
        """``latency_ms`` keeps its pre-#3446 meaning: the PROBE, not the call.

        Before #3446 BOTH coordinators acquired the SDK themselves and then
        called ``probe_db(sdk)``, so the reported latency started AFTER the
        acquisition. Now that ``acquire=`` runs the phase INSIDE ``probe_db``,
        subtracting its elapsed time is what keeps an ``acquire=`` caller and
        an equivalent ``sdk=`` caller reporting the same number — otherwise a
        cold embedded acquisition (up to ``PROBE_SDK_ACQUISITION_BUDGET``,
        and the deadline binds on essentially every cold acquisition there)
        would add ~2s to every chart of ``db.latency_ms``.

        Measured shape (review, PR #5609): a 300ms acquisition reported
        ``latency_ms=309.1`` before this exclusion, against ``1.6`` for the
        equivalent ``sdk=`` shape.

        ⚠️ ASSERTED AS A BRACKETED INTERVAL, NEVER AS AN ABSOLUTE MILLISECOND
        THRESHOLD. Both bounds here used to read ``latency_ms < 250``. On the
        loaded ``test-slow`` lane that bound reded this test as the ONLY
        failure on an otherwise-green shard (PR #10424, run 41202945292): the
        reported number was 583.9 ms out of a ~1084 ms call. The subtraction is
        UNCONDITIONAL in the code at that head, so that reading cannot be the
        acquisition leaking back in — it is a wall-clock stall charged to the
        probe phases (the probe's real work is ~1 ms: the same call measures
        0.9 ms unloaded). An absolute bound on a bare probe measurement
        therefore measures the RUNNER, not this code — pytest's own flaky-test
        guidance ("a test that relies on system state it does not control":
        tight timing expectations are the canonical cause). The contract being
        tested is a RELATION between two intervals read off the same clock in
        the same call, so it is asserted that way — a stall lands on both sides
        of the subtraction and cancels:

            reported  = (call) - (acquisition)              the contract
            excluded  = (call measured HERE) - reported
                      = (acquisition) + this test's bracket  >= acquisition

        LOAD-BEARING (mutation: drop ``- acquisition_elapsed`` from the return):
        ``excluded`` collapses to this test's own bracket (~0 s) instead of the
        acquisition's ~0.5 s, and the assertion below reds. The primary
        discrimination is the acquisition's 0.5 s, not a millisecond threshold.
        The sdk= control is load-bearing too: a 300 ms inflation on that shape
        reds it (minima on both sides, so no single stall can fake either
        direction).

        ⚠️ AND ONE ABSOLUTE CEILING SURVIVES, ON THE 3-SAMPLE MINIMUM — not on
        a bare sample. The relational assertions alone are invariant to a
        SYMMETRIC inflation of both probe phases (probe work growing from ~1 ms
        to ~300 ms inflates both sides and both still hold), so dropping every
        absolute bound would lose the only reading that can see probe-side
        growth. ``acquired_min < 250`` keeps it with the stall sensitivity gone:
        a stall can only inflate ONE of the three samples, so it cannot reach a
        minimum. That is the review's P3 on #10424 and the reason the ceiling
        reads the minimum rather than ``acquired["latency_ms"]``.
        """
        # A leftover abandoned acquisition from an earlier test in this class
        # must not share the single probe slot and be charged to this probe.
        monitoring._reset_probe_worker()

        acquisition = {"elapsed": 0.0}

        def slow_acquire():
            began = time.monotonic()
            time.sleep(0.5)  # unmistakably inside the 2.0s budget
            acquisition["elapsed"] = time.monotonic() - began
            return FakeSDK(db_ok=True)

        # The bracket: the SAME clock around the whole call, so the interval
        # carries whatever the call cost on THIS runner — including a
        # scheduling stall — instead of assuming how fast the runner is.
        #
        # THREE samples, and the MINIMUM is what the cross-shape control reads:
        # a stall can only ever INFLATE one sample, so the smallest of three is
        # the stall-free estimate. That is what lets the control keep asserting
        # a real bound on the sdk= shape (P3, fresh review of #10424) after the
        # absolute millisecond ceiling had to go.
        samples = []
        for _ in range(3):
            bracket_start = time.monotonic()
            acquired = monitoring.probe_db(acquire=slow_acquire)
            acquired_bracket = time.monotonic() - bracket_start
            assert acquired["ok"] is True, acquired
            # The acquisition really did take the time: the exclusion below is
            # observable, not a rounding artifact.
            assert acquisition["elapsed"] >= 0.5, acquisition
            excluded = acquired_bracket - acquired["latency_ms"] / 1000
            # 90% of the acquisition, not 100%: ``excluded`` and
            # ``acquisition["elapsed"]`` are measured on opposite sides of the
            # worker future (the field is ``whole call - acquisition_elapsed``,
            # the callable's own clock is INSIDE it), so an exact comparison
            # leaves only the future-delivery overhead — ~0.1 ms in the very
            # run this test exists for (P3, fresh review of #10424). A 10% band
            # is 50 ms of margin against a change whose un-fixed value is ~0 ms,
            # so no discrimination is lost and no stall can reach it.
            assert excluded >= acquisition["elapsed"] * 0.9, (
                f"the acquire= shape's call took {acquired_bracket * 1000:.1f}ms "
                f"and reported latency_ms={acquired['latency_ms']}, so only "
                f"{excluded * 1000:.1f}ms was excluded while its acquisition "
                f"alone took {acquisition['elapsed']:.3f}s — the reported field "
                "must keep meaning PROBE latency (pre-#3446 semantics), not "
                "silently absorb the acquisition phase (#3446 review)"
            )
            samples.append(acquired["latency_ms"])
        acquired_min = min(samples)
        # The ABSOLUTE ceiling the bare per-sample assertion could not carry
        # (P3, second fresh review of #10424). The pre-#10424 test asserted
        # ``latency_ms < 250`` on ONE sample and reddened a green shard on a
        # 583.9 ms reading that measured a STALLED RUNNER, not probe work —
        # which is why the bare-sample threshold had to go. The MINIMUM of the
        # three samples is the quiet reading a ceiling can safely be applied
        # to: a stall can only inflate one sample, so it cannot reach this.
        # What it restores is the only discrimination the relational
        # assertions lack — both `excluded >= acquisition * 0.9` and
        # `supplied_min < acquired_min + 50` are INVARIANT to a symmetric
        # inflation of both phases (if the probe's own work grew from ~1 ms to
        # ~300 ms, every side grows together and both still hold). Measured on
        # a quiet box: ~1 ms against a 250 ms ceiling.
        assert acquired_min < 250, (
            f"the quietest of three acquire= probes reported "
            f"latency_ms={acquired_min} (samples={samples}) — probe latency is "
            "~1 ms of real work, so this is probe-side work that grew (or all "
            "three samples stalled), not a runner artefact; the acquisition "
            "must stay OUTSIDE the reported field (#3446)"
        )

        # The equivalent sdk= shape reports the SAME ORDER — the acquisition's
        # cost belongs to NEITHER (the module docstring's claim). Minima on both
        # sides, so this is stall-proof as well: a regression that inflates the
        # sdk= shape cannot hide in a quiet sample, and a stall cannot manufacture
        # a failure from one. The band is 50 ms — far below the 500 ms acquisition
        # it sits under, far above the ~1 ms both shapes actually report.
        supplied_samples = []
        for _ in range(3):
            supplied = monitoring.probe_db(FakeSDK(db_ok=True))
            assert supplied["ok"] is True, supplied
            supplied_samples.append(supplied["latency_ms"])
        supplied_min = min(supplied_samples)
        assert supplied_min < acquired_min + 50, (
            f"the sdk= shape reports latency_ms={supplied_min} against "
            f"{acquired_min} for the acquire= shape — the acquisition's "
            "exclusion exists to make those the SAME order, so the sdk= shape "
            "is charging something the acquire= shape is not"
        )

    def test_queued_acquisition_names_the_wait_not_an_overrun(self):
        """An acquisition that never STARTED must not read as one that ran.

        The worker-side ``started`` event is the same never-ran/overran
        discrimination ``_probe_once`` applies to its query phase — the review
        P1 PR #3217 mandated for exactly this class (a submission queued behind
        another probe's cold start was reported as that phase's own overrun).
        Without it the error text names a callable that never executed, which
        is the misattribution the third spelling exists to prevent.

        LOAD-BEARING (mutation: drop the ``if not started.is_set()`` branch):
        the message becomes the acquisition-timeout spelling and this reds.
        """
        worker = monitoring._probe_worker()
        try:
            # Occupy the SINGLE slot for longer than the acquisition budget, so
            # the acquisition below is submitted but never picked up. THIS
            # submit is the occupier — its future is deliberately unread.
            worker.submit(lambda: time.sleep(0.6))
            ran = {"n": 0}

            def never_picked_up():
                ran["n"] += 1
                return FakeSDK(db_ok=True)

            budget = 0.05
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(monitoring, "PROBE_SDK_ACQUISITION_BUDGET", budget)
                result = monitoring.probe_db(acquire=never_picked_up)

            assert ran["n"] == 0, "the acquisition ran — the slot was not busy"
            assert result["ok"] is False
            assert result["error"] == (
                f"{monitoring._PROBE_ACQUISITION_QUEUED_MSG}{budget}s"), (
                f"a QUEUED acquisition reported {result['error']!r} — the "
                "spelling must name the WAIT, not an overrun of a callable "
                "that never ran (#3446 review / PR #3217)"
            )
        finally:
            # Drop the occupied worker so a later test is not queued behind the
            # occupier's sleep (the documented escape hatch; the old thread is
            # a daemon and is abandoned, never joined).
            monitoring._reset_probe_worker()

    def test_malformed_acquire_is_a_call_error_not_a_db_failure(self):
        """A non-callable or null-returning ``acquire`` is a CALL error.

        Reporting these through the degraded dict labels a downstream
        ``AttributeError`` (``'NoneType' object has no attribute '_get_proj'``)
        as an unreachable graph — the same misattribution class the phase
        spellings exist to remove.

        LOAD-BEARING (mutations: drop the ``if not callable(acquire)`` guard →
        the first ``pytest.raises`` reds; drop the post-acquisition ``if sdk is
        None`` guard → the second reds).
        """
        with pytest.raises(ValueError, match="zero-arg callable"):
            monitoring.probe_db(acquire=42)
        with pytest.raises(ValueError, match="returned no SDK handle"):
            monitoring.probe_db(acquire=lambda: None)

    def test_probe_db_enters_exactly_the_declared_enforced_phases(
            self, monkeypatch):
        """The derivation is a sum over a phase SET — pin the set in code.

        A bound that is a sum over three constants is only a bound if
        ``probe_db`` can enter no other phase. The tests that pin the
        derivation recompute CONSTANTS (the derivation lock is
        ``tests/test_health_ready_nonblocking.py``), so they cannot see a phase
        added to ``probe_db``. One other test in this file also counts
        submissions, but it asserts a literal ``1`` on the SETUP early-return
        path, where the query is never submitted — it does not pin the path
        this test takes. What this test pins is the case in which the
        submission count equals the size of the phase SET: a non-retrying
        successful call entering each declared phase exactly once. That was the
        one premise of the proof that prose alone held up.

        The load-bearing half is the SUBMISSION COUNT, not the recorded tuple:
        ``_PROBE_LAST_PHASES`` is self-reported by ``probe_db`` from a
        hand-maintained list, so on its own it proves only that the declaration
        and the recording agree — a phase whose author forgot to record it
        would stay invisible. Counting the bounded waits that actually reach
        ``_probe_worker`` cannot be fooled that way.

        SCOPE of that count, stated because it is narrower than "any fourth
        phase": the ``len(declared)`` equality holds on a NON-RETRYING
        successful call, which enters each declared phase exactly once. A fourth
        phase that bounds its wait on the shared probe worker on THIS path
        raises the count to 4, whether or not anyone named it. The transient
        retry is the one other branch that submits bounded waits, and its
        composition is pinned separately below. A phase added on any OTHER
        branch — one gated on ``setup_timeout``, say — would submit more waits
        without being counted here, so it must still be added to the derivation
        by hand. That is also why the derivation sums the SET and not a global
        submission total: a total would charge the retry's re-entry as if it
        were new phases.

        LOAD-BEARING (mutation: insert a new bounded phase in ``probe_db`` —
        e.g. ``_acquire_on_probe_worker(lambda: None, 0.5)`` right before
        ``_probe_once`` — WITHOUT appending its name): ``submits`` becomes 4
        and this reds. The record assertions alone would NOT have caught that
        — which is why the count is here. The retry delta at the end reds on a
        bounded wait added on the RETRY branch, which the ``len(declared)``
        equality cannot see.
        """
        declared = monitoring._PROBE_ENFORCED_PHASES
        assert declared == ("sdk_acquisition", "projection_setup",
                            "reachability_query"), declared

        real_worker = monitoring._probe_worker
        submits = {"n": 0}

        class _CountingWorker:
            def submit(self, fn):
                submits["n"] += 1
                return real_worker().submit(fn)

        monkeypatch.setattr(monitoring, "_probe_worker", _CountingWorker)

        acquired = monitoring.probe_db(acquire=lambda: FakeSDK(db_ok=True))
        assert acquired["ok"] is True, acquired
        assert declared == monitoring._PROBE_LAST_PHASES, (
            f"probe_db entered {monitoring._PROBE_LAST_PHASES!r} but the "
            f"derivation declares {declared!r}"
        )
        assert submits["n"] == len(declared), (
            f"probe_db submitted {submits['n']} bounded waits to the shared "
            f"probe worker but the derivation sums {len(declared)} phases "
            f"({declared!r}) — a phase the outer bound does not account for "
            "makes it an under-estimate (#3446)"
        )

        before = submits["n"]
        supplied = monitoring.probe_db(FakeSDK(db_ok=True))
        assert supplied["ok"] is True, supplied
        assert declared[1:] == monitoring._PROBE_LAST_PHASES, (
            f"the ``sdk=`` shape entered {monitoring._PROBE_LAST_PHASES!r} — "
            "it must not run the acquisition phase, because that cost belongs "
            "to whichever caller acquired the handle"
        )
        assert submits["n"] - before == len(declared) - 1, (
            "the ``sdk=`` shape must submit one bounded wait FEWER (there is "
            "no acquisition phase — the caller acquired the handle)"
        )

        # The #1565 retry is the ONE other branch that submits bounded waits.
        # Pin its composition too, or a phase added there would inflate the
        # real inner total while every assertion above stayed green.
        before_retry = submits["n"]
        retried = monitoring.probe_db(
            acquire=lambda: TransientOnceSDK({"probe": 0}))
        assert retried["ok"] is True, retried
        assert declared == monitoring._PROBE_LAST_PHASES, (
            f"the transient retry entered {monitoring._PROBE_LAST_PHASES!r} — "
            "it must ride the SAME phases rather than add one (#3446)"
        )
        # 1 acquisition + the first attempt's setup (its transient connect
        # failure returned before the query) + the retry's two probe phases.
        assert submits["n"] - before_retry == len(declared) + 1, (
            "the transient retry must submit the acquisition once, the first "
            "attempt's setup, and the retry's two phases — an extra bounded "
            "wait on the retry branch would make the outer bound an "
            "under-estimate (#3446)"
        )


class TransientOnceSDK:
    """First ``_get_proj`` fails transiently, the second succeeds — the #1565
    retry shape, with a counter so the test can prove how many PROBES ran."""

    def __init__(self, calls):
        self._calls = calls

    def _get_proj(self):
        import redis.exceptions as redis_exc

        self._calls["probe"] += 1
        if self._calls["probe"] == 1:
            raise redis_exc.ConnectionError("transient connect refused")
        proj = MagicMock()
        proj.g.query.return_value = MagicMock(result_set=[[1]])
        return proj


class TestProbeSetupTimeoutResolution:
    """#3143 review: the operator knob is read at CALL time and is tolerant.

    An import-time read would be frozen before ``mcp_server._load_dotenv()``
    runs (so a repo-root `.env` value would be silently ignored), and an
    unguarded ``float()`` would brick ``import tortoise.sdk`` on a blank or
    malformed value (the shipped `.env.example` line is blank-valued).
    """

    def test_unset_env_uses_default(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_PROBE_SETUP_TIMEOUT", raising=False)
        assert monitoring.probe_setup_timeout() == monitoring.PROBE_SETUP_TIMEOUT

    def test_env_override_resolved_at_call_time(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", "42.5")
        assert monitoring.probe_setup_timeout() == 42.5

    @pytest.mark.parametrize("raw,expected", [
        ("1.5", 1.5),     # inclusive lower bound — same budget as /health
        ("300", 300.0),   # inclusive upper bound
    ])
    def test_env_bounds_are_inclusive(self, monkeypatch, raw, expected):
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", raw)
        assert monitoring.probe_setup_timeout() == expected

    @pytest.mark.parametrize("raw", [
        "",       # the documented blank form
        "   ",
        "abc",    # non-numeric
        "20s",
        "0",      # would be an instant permanent timeout
        "-5",
        "nan",
        "inf",
        "0.1",    # below PROBE_TIMEOUT: can only false-degrade a reachable graph
        "1e-9",   # …and this reads as "valid" without the lower BOUND
        "300.001",  # just above the accepted maximum
        "1e12",
    ])
    def test_bad_env_falls_back_to_default_never_raises(self, monkeypatch, raw):
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", raw)
        assert monitoring.probe_setup_timeout() == monitoring.PROBE_SETUP_TIMEOUT

    @pytest.mark.parametrize("raw", ["abc", "0.1", "300.001", "nan"])
    def test_invalid_env_warns_before_falling_back(
            self, monkeypatch, caplog, raw):
        """The operator-visible contract: an invalid value is not silent — the
        warning names the variable AND the fallback it substituted, so a
        typo'd 0.1 is not discovered only via a resumed false-degrade."""
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", raw)
        with caplog.at_level("WARNING", logger="tortoise.monitoring"):
            monitoring.probe_setup_timeout()
        assert "TORTOISE_PROBE_SETUP_TIMEOUT" in caplog.text, caplog.text
        assert f"using {monitoring.PROBE_SETUP_TIMEOUT}s" in caplog.text, caplog.text

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_blank_env_is_silent(self, monkeypatch, caplog, raw):
        """The shipped ``.env.example`` line is blank-valued, so warning on
        blank would warn on every default deployment."""
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", raw)
        with caplog.at_level("WARNING", logger="tortoise.monitoring"):
            assert monitoring.probe_setup_timeout() == monitoring.PROBE_SETUP_TIMEOUT
        assert [r for r in caplog.records
                if r.name.startswith("tortoise.monitoring")] == []

    def test_valid_env_is_silent(self, monkeypatch, caplog):
        """A valid in-range value is honoured silently — the warning path
        must not fire for it (e.g. a log hoisted above the early return)."""
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", "42.5")
        with caplog.at_level("WARNING", logger="tortoise.monitoring"):
            assert monitoring.probe_setup_timeout() == 42.5
        assert [r for r in caplog.records
                if r.name.startswith("tortoise.monitoring")] == []

    def test_mcp_tortoise_health_honors_env_override(self, monkeypatch):
        """The `.env` knob must actually reach the tool (call-time read),
        which the old import-time constant did not."""
        from tortoise import mcp_server
        from tortoise.mcp_auth import _transport_mode

        captured = {}
        real_metrics = monitoring.metrics

        def spy_metrics(*args, **kwargs):
            captured.update(kwargs)
            return real_metrics(*args, **kwargs)

        monkeypatch.setattr(monitoring, "metrics", spy_metrics)
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", "7")
        monkeypatch.setattr(mcp_server, "_get_org_sdk",
                            lambda: FakeSDK(db_ok=True, graph_size=3))
        token = _transport_mode.set("http")
        try:
            result = mcp_server.tortoise_health()
        finally:
            _transport_mode.reset(token)
        assert result["status"] == "ok", result
        assert captured["setup_timeout"] == 7.0


class TestMetricsFunction:
    """metrics() function tests."""

    def test_no_sdk_returns_honest_unknown_never_degraded(self):
        """#2202: NO probe target (no sdk= arg, nothing registered) is an
        unverified handle, NOT an observed component failure — the report must
        be an accurate intermediate state (unknown, db.ok=None), never
        'degraded'. Reporting degraded here is the onboarding lie: the HTTP
        daemon/hosted surfaces never register the module-global, so the old
        code claimed the served system was broken while /health said ok."""
        monitoring._sdk = None
        result = monitoring.metrics()
        assert result["status"] == "unknown"
        assert result["falkordb"] == "no_sdk_registered"
        assert result["db"] == {"ok": None, "observed": False, "latency_ms": 0.0,
                                "error": "no_sdk_registered"}
        assert result["graph_size"] == 0

    def test_registered_sdk_returns_ok(self):
        """The module-global handle (stdio path: main() registers it) still
        works when no explicit sdk= is passed."""
        monitoring._sdk = FakeSDK(db_ok=True, graph_size=7)
        result = monitoring.metrics()
        assert result["status"] == "ok"
        assert result["falkordb"] == "connected"
        assert result["db"]["ok"] is True
        assert "latency_ms" in result["db"]
        assert result["graph_size"] == 7

    def test_broken_db_returns_degraded(self):
        """#2202 pin: degraded is reserved for an observed probe FAILURE — a
        real component failing — never for a missing registration."""
        monitoring._sdk = FakeSDK(db_ok=False)
        result = monitoring.metrics()
        assert result["status"] == "degraded"
        assert "connection refused" in result["falkordb"]
        assert result["db"]["ok"] is False
        assert result["db"]["observed"] is True
        assert "connection refused" in result["db"]["error"]

    def test_includes_uptime(self):
        monitoring._sdk = FakeSDK()
        result = monitoring.metrics()
        assert result["uptime"] >= 0


class TestMetricsExplicitSdkArg:
    """metrics(sdk=...) — #2202: serving surfaces pass the SDK whose graph
    they actually serve so the report reflects the real graph even when the
    module-global handle is unregistered (HTTP daemon/hosted paths)."""

    def test_explicit_healthy_sdk_returns_ok_when_nothing_registered(self):
        """The #2202 regression: daemon-served (unregistered module-global)
        but healthy → ok, exactly as /health reports."""
        monitoring._sdk = None
        result = monitoring.metrics(sdk=FakeSDK(db_ok=True, graph_size=42))
        assert result["status"] == "ok"
        assert result["falkordb"] == "connected"
        assert result["db"]["ok"] is True
        assert result["graph_size"] == 42
        assert "no_sdk_registered" not in str(result)

    def test_explicit_broken_sdk_returns_degraded(self):
        """degraded still fires when the SERVED graph's probe actually fails
        — the fix narrows degraded to real component failures only."""
        monitoring._sdk = None
        result = monitoring.metrics(sdk=FakeSDK(db_ok=False))
        assert result["status"] == "degraded"
        assert result["db"]["ok"] is False
        assert "connection refused" in result["db"]["error"]

    def test_explicit_sdk_overrides_registered_global(self):
        """sdk= is authoritative when passed — an explicit target never falls
        through to (or masks itself as) the module-global handle."""
        monitoring._sdk = FakeSDK(db_ok=False)
        result = monitoring.metrics(sdk=FakeSDK(db_ok=True, graph_size=3))
        assert result["status"] == "ok"
        assert result["graph_size"] == 3
        # And the reverse: a healthy registered handle must not mask a broken
        # explicitly-passed serving SDK.
        monitoring._sdk = FakeSDK(db_ok=True)
        result = monitoring.metrics(sdk=FakeSDK(db_ok=False))
        assert result["status"] == "degraded"

    def test_no_taxonomy_roundtrip_when_probe_failed(self):
        """#2202 (review fix): a FAILED probe must not drag an extra taxonomy
        graph round-trip onto the degraded health call (a dead DB degrades
        fast, bounded by the RETURN-1 probe only) — and the skipped count
        never inflates the ``errors`` field this same response reports."""
        calls = {"taxonomy": 0}

        class BrokenSDK(FakeSDK):
            def __init__(self):
                super().__init__(db_ok=False)

            def graph_overview(self, section=None, **kwargs):
                calls["taxonomy"] += 1
                return {"Point": 5}

        monitoring._sdk = None
        result = monitoring.metrics(sdk=BrokenSDK())
        assert result["status"] == "degraded"
        assert calls["taxonomy"] == 0
        assert result["graph_size"] == 0
        # #3253: a skipped count is NOT a measured 0 — say so per call.
        assert result["graph_size_error"] is not None


class TestGraphSizeMeasurementIsBoundedAndReported:
    """#3253: the ``graph_size`` taxonomy round-trip in ``metrics()``.

    Two defects, one shape. (1) The count ran on the CALLER thread with no
    budget of its own, so a server that answered ``RETURN 1`` promptly but
    stalled on the five label ``COUNT``s pinned the health call for as long as
    the server stalled — the MCP ``tortoise_health`` tool and ``serve_health``
    both. (2) A count that RAISED was swallowed (``record_error()``) and the
    report stayed ``status="ok"`` / ``graph_size: 0``, identical to a genuinely
    empty graph on the same call; only the process-lifetime ``errors`` counter
    moved, so telling them apart took a second call.

    The fix bounds the count (``GRAPH_SIZE_TIMEOUT``, on a DEDICATED daemon
    worker so it can never occupy the probe slot) and reports per-call
    whether the value was MEASURED via ``graph_size_error`` (``None`` ==
    measured, so a 0 is a real empty graph; a string == not measured).
    """

    class EmptySDK(FakeSDK):
        """A reachable graph with no nodes — a REAL measured zero."""

        def graph_overview(self, section=None, **kwargs):
            return {"Point": 0, "Event": 0}

    class BoomSDK(FakeSDK):
        def graph_overview(self, section=None, **kwargs):
            raise RuntimeError("count failed")

    def test_success_reports_a_measured_value(self):
        monitoring._sdk = None
        result = monitoring.metrics(sdk=FakeSDK(db_ok=True, graph_size=42))
        assert result["graph_size"] == 42
        # None is the "measured" signal, so 42 needs no caveat.
        assert result["graph_size_error"] is None

    def test_empty_graph_is_a_measured_zero(self):
        monitoring._sdk = None
        result = monitoring.metrics(sdk=self.EmptySDK(db_ok=True))
        assert result["graph_size"] == 0
        assert result["graph_size_error"] is None, (
            "a genuinely empty graph must read as measured, not unavailable")

    def test_count_failure_is_distinguishable_from_empty_without_diffing_errors(
            self):
        """THE #3253 DISCRIMINATOR. Assert the DISTINCTION, not just a
        number: on the SAME per-call report, an empty graph and a failed count
        share ``status`` + ``graph_size`` (so the old reader could not tell
        them apart) but differ on ``graph_size_error`` — no second call, no
        cumulative-counter diff."""
        monitoring._sdk = None
        empty = monitoring.metrics(sdk=self.EmptySDK(db_ok=True))
        failed = monitoring.metrics(sdk=self.BoomSDK(db_ok=True))

        # The pre-#3253 observable really is identical — this is the defect.
        assert (empty["status"], empty["graph_size"]) == (
            failed["status"], failed["graph_size"])

        # The per-call marker is what separates them.
        assert empty["graph_size_error"] is None
        assert failed["graph_size_error"] is not None
        assert "count failed" in failed["graph_size_error"]
        # The failure is still recorded (never raised) for the Prometheus
        # counter consumer — the marker is additive, not a replacement.
        assert failed["errors"] > empty["errors"]

    def test_stalled_count_is_bounded_and_reported(self, monkeypatch):
        """A reachable server that stalls on the label counts must not pin
        the health call: ``metrics()`` returns inside the count budget with an
        explicit unavailability marker instead of hanging."""
        import threading

        monkeypatch.setattr(monitoring, "GRAPH_SIZE_TIMEOUT", 0.05)
        release = threading.Event()

        class StallSDK(FakeSDK):
            def graph_overview(self, section=None, **kwargs):
                # Parked on the DEDICATED graph-size worker, not the caller.
                release.wait(5.0)
                return {"Point": 1}

        try:
            started = time.monotonic()
            result = monitoring.metrics(sdk=StallSDK(db_ok=True))
            elapsed = time.monotonic() - started
        finally:
            release.set()

        assert result["status"] == "ok"
        assert result["graph_size"] == 0
        assert result["graph_size_error"] is not None, result
        assert "budget" in result["graph_size_error"]
        assert elapsed < 1.0, f"metrics() did not honour the count budget: {elapsed:.2f}s"

    def test_stalled_count_never_occupies_the_probe_slot(self, monkeypatch):
        """Isolation: the count runs on its OWN worker, so a stalled count
        cannot hold the single probe slot and turn a graph_size problem into a
        false ``degraded`` on the next probe (#3143's symptom class)."""
        import threading

        monkeypatch.setattr(monitoring, "GRAPH_SIZE_TIMEOUT", 0.05)
        release = threading.Event()

        class StallSDK(FakeSDK):
            def graph_overview(self, section=None, **kwargs):
                release.wait(5.0)
                return {"Point": 1}

        try:
            stalled = monitoring.metrics(sdk=StallSDK(db_ok=True))
            assert stalled["graph_size_error"] is not None
            # The count thread is STILL parked on the graph-size worker here;
            # the probe lane must be unaffected.
            started = time.monotonic()
            probe = monitoring.probe_db(FakeSDK(db_ok=True))
            elapsed = time.monotonic() - started
        finally:
            release.set()
        assert probe["ok"] is True, probe
        assert elapsed < 1.0, f"the probe lane queued behind the count: {elapsed:.2f}s"

    def test_wedged_count_is_bounded_and_reset_restores_measurement(
            self, monkeypatch):
        """#3253 review P2 — the post-stall behaviour no test covered.

        ONE permanently stalled ``taxonomy()`` count wedges the single
        graph-size slot for the life of the process, because the worker is a
        singleton and the stalled ``taxonomy()`` is abandoned, not cancelled.
        Two properties
        must hold and neither was pinned: (a) every LATER ``metrics()`` call
        is still bounded — it queues behind the wedged slot and pays the
        budget (failing fast only once the backlog of 32 is FULL), never
        unbounded; and (b) ``_reset_graph_size_worker()`` drops the wedged
        worker so ``graph_size`` is measurable again with no restart. Pre-fix
        there was no reset seam at all, so (b) could not pass.
        """
        import threading

        budget = 0.05
        monkeypatch.setattr(monitoring, "GRAPH_SIZE_TIMEOUT", budget)
        release = threading.Event()

        class StallSDK(FakeSDK):
            def graph_overview(self, section=None, **kwargs):
                # Parked on the graph-size worker until the test ends — never
                # returns during the loop, so the slot stays wedged.
                release.wait(30.0)
                return {"Point": 1}

        try:
            # The first call is abandoned at the budget; the worker is left
            # wedged on the stalled count.
            first = monitoring.metrics(sdk=StallSDK(db_ok=True))
            assert first["graph_size_error"] is not None, first

            # (a) Later calls queue behind the wedged slot and each pay the
            # budget — but none may be UNBOUNDED. A generous absolute bound
            # (matching this file's 1.0s tolerance for a 0.05s budget):
            # pre-fix an unbounded call would ride the stalled count instead.
            for i in range(3):
                started = time.monotonic()
                result = monitoring.metrics(sdk=StallSDK(db_ok=True))
                elapsed = time.monotonic() - started
                assert result["graph_size_error"] is not None, (i, result)
                assert result["graph_size"] == 0, (i, result)
                assert elapsed < 1.0, (
                    f"post-stall metrics() call {i} was not bounded: "
                    f"{elapsed:.4f}s (budget {budget}s)")

            # (b) The recovery seam: drop the wedged worker and the very next
            # count is measurable again. Without it, graph_size stayed
            # unmeasured for the process lifetime.
            monitoring._reset_graph_size_worker()
            recovered = monitoring.metrics(
                sdk=FakeSDK(db_ok=True, graph_size=7))
            assert recovered["graph_size"] == 7, recovered
            assert recovered["graph_size_error"] is None, recovered
        finally:
            release.set()
            monitoring._reset_graph_size_worker()

    def test_probe_failure_marks_graph_size_unavailable(self):
        """A degraded report must not leave ``graph_size_error`` as None —
        that would present its ``graph_size: 0`` as a measured empty graph."""
        monitoring._sdk = None
        result = monitoring.metrics(sdk=FakeSDK(db_ok=False))
        assert result["status"] == "degraded"
        assert result["graph_size_error"] is not None

    def test_missing_probe_target_marks_graph_size_unavailable(self):
        monitoring._sdk = None
        result = monitoring.metrics()
        assert result["status"] == "unknown"
        assert result["graph_size"] == 0
        assert result["graph_size_error"] is not None

    def test_own_timeout_that_lands_after_the_budget_expired_is_kept(
            self, monkeypatch):
        """#11962 review — the THIRD site of the defect the seams fixed.

        ``future.result(timeout=…)`` and ``future.done()`` are two reads with a
        window between them, and a bare ``raise`` inside that window re-raises
        the CAUGHT exception — the budget's own empty-message ``TimeoutError`` —
        so a count that failed on its own (a redis socket read timeout) is
        reported as a slow count. That is the same shape ``run_control_plane_call``
        and ``reawait_control_plane_call`` fixed in #11961, three lines under the
        comment asserting the invariant it violated.

        The window is reproduced with a settled future whose WAIT still raises
        the budget's expiry: a timing race made into a FACT, because no
        ``time.sleep`` can land inside a microsecond-wide window deterministically.

        RED on the pre-fix code: the propagated exception is the budget's
        empty-message ``TimeoutError``, which does not name the store at all.
        """
        class _LandedAfterTheWaitExpired:
            """The ``done()`` window: the wait raised, the worker has landed."""

            def result(self, timeout=None):
                raise concurrent.futures.TimeoutError()  # the BUDGET's expiry

            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return TimeoutError("redis socket read timeout")

        monkeypatch.setattr(
            monitoring, "daemon_worker",
            lambda name, **kw: SimpleNamespace(
                submit=lambda fn: _LandedAfterTheWaitExpired()))

        with pytest.raises(TimeoutError, match="redis socket read timeout") as caught:
            monitoring._bounded_graph_size(
                SimpleNamespace(taxonomy=lambda: {"Point": 1}), 0.05)
        # ...and the budget is not DISPLAYED as its context: a plain ``raise``
        # re-installs it with ``__suppress_context__`` False (measured), which is
        # the "during handling the above" artifact #11961 exists to delete.
        assert caught.value.__suppress_context__ is True, (
            "the propagated count failure still carries the budget's expiry as "
            f"its displayed context: __context__={caught.value.__context__!r}")

    def test_a_count_that_lands_after_the_budget_expired_is_returned(
            self, monkeypatch):
        """#11962 review — the OTHER outcome in that window: the count SUCCEEDED.

        ``_bounded_graph_size``'s arm reads ``future.exception()`` and, when it is
        not None, re-raises it. When it IS None — the worker landed a SUCCESS
        inside the same window — control used to fall through to the budget
        ``TimeoutError``, so ``metrics()`` published
        ``graph_size_error="…exceeded its Ns budget"`` with ``graph_size: 0`` for
        a count that actually COMPLETED: an overrun that did not happen, against
        an answer that exists. The sibling site ``_acquire_on_probe_worker``
        (fixed earlier in this PR) answers this window the opposite way, so the
        same window had two contrary answers.

        RED on the pre-fix code: the budget ``TimeoutError`` is raised and this
        test never sees ``7``.
        """
        class _LandedSuccessAfterTheWaitExpired:
            """The ``done()`` window, with a successful outcome."""

            def result(self, timeout=None):
                if timeout is not None:
                    raise concurrent.futures.TimeoutError()  # the BUDGET's expiry
                return {"Point": 3, "Edge": 4}

            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return None

        monkeypatch.setattr(
            monitoring, "daemon_worker",
            lambda name, **kw: SimpleNamespace(
                submit=lambda fn: _LandedSuccessAfterTheWaitExpired()))

        assert monitoring._bounded_graph_size(
            SimpleNamespace(taxonomy=lambda: {}), 0.05) == 7

    def test_a_landed_count_error_keeps_its_own_cause(self, monkeypatch):
        """#11962 review — the same two halves at the THIRD site.

        The sibling row pins the half a plain ``raise`` gets wrong (the budget
        stays DISPLAYED as the count error's context). This one pins the half
        ``from None`` gets wrong: a count error raised ``from <inner>`` must keep
        that cause, so ``from None`` is not a valid way to suppress the budget
        here either.

        RED under ``from None`` at this site (measured): the class is unchanged
        and only this assertion reds.
        """
        def _raised_from_inner():
            try:
                raise OSError("conn reset")
            except OSError as inner:
                try:
                    raise TimeoutError("redis socket read timeout") from inner
                except TimeoutError as outer:
                    return outer

        landed = _raised_from_inner()

        class _LandedAfterTheWaitExpired:
            def result(self, timeout=None):
                raise concurrent.futures.TimeoutError()  # the BUDGET's expiry

            def done(self):
                return True

            def cancelled(self):
                return False

            def exception(self):
                return landed

        monkeypatch.setattr(
            monitoring, "daemon_worker",
            lambda name, **kw: SimpleNamespace(
                submit=lambda fn: _LandedAfterTheWaitExpired()))

        with pytest.raises(
                TimeoutError, match="redis socket read timeout") as caught:
            monitoring._bounded_graph_size(
                SimpleNamespace(taxonomy=lambda: {"Point": 1}), 0.05)

        assert isinstance(caught.value.__cause__, OSError), (
            "the count error's own chain was discarded — its __cause__ is "
            f"{caught.value.__cause__!r}, not the OSError it was raised from")


class TestProbeNeverAskedStatus:
    """#3683: a probe that never reached the reachability query is reported
    ``unknown`` ("could not tell"), never ``degraded`` — ``degraded`` means an
    OBSERVED failure, and the ``metrics()`` docstring already reserved the
    state. The defect was that ``db["ok"] is False`` mapped EVERY probe
    failure to degraded, so interleavings A and B (the shared probe slot held
    for the whole allowance) were only distinguishable in error prose.

    The held-slot reproductions of BOTH interleavings live in
    ``TestProbeQueueIsolation`` and ``TestProbeSetupBudget`` at the
    ``_probe_once`` layer; these pin
    the mapping the issue asks for at the ``metrics()`` layer, plus the
    observed-failure control that must NOT move.
    """

    def test_never_asked_probe_reports_unknown_not_degraded(self, monkeypatch):
        """Interleaving A's shape through ``metrics()``: the explicit
        allowance is consumed by the cold-start, so the reachability question
        was never asked. The report must be the documented non-verdict."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        sdk = SlowColdStartSDK(delay=0.2)
        result = monitoring.metrics(sdk=sdk, setup_timeout=0.05)
        assert result["status"] == "unknown", result
        assert result["db"]["ok"] is None
        assert result["db"]["observed"] is False
        assert result["db"]["error"].startswith(
            monitoring._PROBE_SETUP_TIMEOUT_MSG), result["db"]["error"]
        assert result["graph_size"] == 0
        assert result["graph_size_error"] is not None
        # ran_query == 0 is the PROOF the DB was never contacted.
        assert sdk.query_calls == 0

    def test_observed_failure_still_degrades(self):
        """CONTROL for the routing: a real raised failure (the DB was
        contacted and refused) keeps ``degraded`` — the fix must not blunt
        the signal for a genuinely broken DB."""
        result = monitoring.metrics(sdk=FakeSDK(db_ok=False))
        assert result["status"] == "degraded"
        assert result["db"]["observed"] is True
        assert "connection refused" in result["db"]["error"]

    def test_saturated_backlog_refusal_is_not_an_observation(self, monkeypatch):
        """#3683 review: a submission REFUSED by a saturated worker backlog
        never ran ``_setup``, so the DB was never contacted — that is an
        UNOBSERVED probe, not a degraded one (mirrors the query-phase
        refusal branch). Pinned because the setup-phase refusal shares the
        ``concurrent.futures.TimeoutError`` base with a callable that raised."""
        import threading
        import time

        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        release = threading.Event()
        worker = monitoring._SingleSlotWorker(
            "test-saturated-backlog", workers=1, max_backlog=1)
        monkeypatch.setattr(monitoring, "_PROBE_WORKER", worker)
        try:
            worker.submit(lambda: release.wait(10))  # occupy the single slot
            time.sleep(0.05)
            worker.submit(lambda: None)  # fill the 1-deep backlog

            class Stub:
                def _get_proj(self):
                    return None

            ok, error, transient, observed = monitoring._probe_once(
                Stub(), timeout=0.05)
            assert ok is False
            assert observed is False, (ok, error, observed)
            assert transient is False, transient
            assert "backlog full" in error, error
        finally:
            release.set()


class TestProbeSetupBudget:
    """#3143: the probe's cost is the projection cold-start, not `RETURN 1`.

    `_probe_once` used to bound ``sdk._get_proj()`` AND ``RETURN 1`` with the
    same 1.5s liveness budget. The cold-start is not a reachability signal —
    it is connect + `_ensure_indexes()` and, on a large graph, an index build
    over the whole graph — so a fully-reachable big graph timed out during
    setup and was reported ``db.ok=false`` / ``status=degraded`` /
    ``graph_size=0``: the onboarding gate lie. A REQUEST-PATH liveness gate
    keeps the tight bound (a fast-degrade gate, #1384); the on-demand MCP
    health tool gets an explicit setup allowance, and so does a BACKGROUND
    liveness refresher whose request path reads an in-memory snapshot (#2988/
    #3243 — see ``monitoring.PROBE_SETUP_TIMEOUT``).
    """

    def test_platform_liveness_budget_still_times_out_on_a_slow_cold_start(
            self, monkeypatch):
        """Unchanged platform behavior: a cold-start that overruns
        PROBE_TIMEOUT still reports a bounded timeout, never a hang. The
        message names the SETUP phase (the cold-start is what overran) and the
        reachability query is never reached — there is no second budget."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        sdk = SlowColdStartSDK(delay=0.2)
        result = monitoring.probe_db(sdk)
        assert result["ok"] is False
        assert result["observed"] is False  # #3683: never reached the query
        assert "setup timeout" in result["error"], result["error"]
        assert sdk.query_calls == 0

    def test_metrics_default_shape_forwards_no_allowance(self, monkeypatch):
        """#3143 review: the request-path liveness surface that reaches the probe
        through ``metrics()`` (the standalone ``serve_health`` server) passes NO
        allowance, so the #1384 fast-degrade contract holds. A REQUEST-PATH
        liveness probe cannot absorb the allowance as gate latency; the callers
        that DO pass it (the MCP tool, and the selfhost liveness refresher — a
        background refresher whose request path reads an in-memory snapshot,
        #2988/#3243) are pinned in their own files: ``tests/test_selfhost.py``
        and ``tests/test_selfhost_health_probe_executor.py`` here, hosted
        ``_probe_db``/``_READY_PROBE`` in ``tests/test_hosted_api.py``. A
        refactor that had ``metrics()`` resolve the allowance itself (the
        natural 'make all callers benefit' change) would give this surface a
        multi-second cold-start; this pins the explicit ``setup_timeout=None``
        it forwards AND the resulting status. #3683 CORRECTION: that status is
        now ``unknown``, not ``degraded`` — the cold-start overran so the
        reachability query never ran, which is NOT an observed failure (the
        bound and the HTTP surface are unchanged; only the label moved to the
        documented "could not tell" state)."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        forwarded = {}
        real_probe_db = monitoring.probe_db

        def spy_probe_db(target, setup_timeout=None):
            forwarded["setup_timeout"] = setup_timeout
            return real_probe_db(target, setup_timeout=setup_timeout)

        monkeypatch.setattr(monitoring, "probe_db", spy_probe_db)
        result = monitoring.metrics(sdk=SlowColdStartSDK(delay=0.2))
        assert forwarded["setup_timeout"] is None, forwarded
        assert result["status"] == "unknown"
        assert result["db"]["ok"] is None
        assert result["db"]["observed"] is False
        assert "setup timeout" in result["db"]["error"]
        assert result["graph_size"] == 0  # no taxonomy round-trip on a failed probe

    def test_query_phase_keeps_its_own_budget_with_an_allowance(
            self, monkeypatch):
        """#3143 review: an explicit allowance must NOT be inherited by the
        reachability query — the query keeps its own fresh ``PROBE_TIMEOUT``,
        so the total stays ``setup_timeout + PROBE_TIMEOUT``. A regression
        setting ``query_budget = setup_timeout`` (or the whole total) could pin
        a black-hole query for the full allowance and would pass every other
        test in this file."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        calls = []

        class SlowQuerySDK:
            def _get_proj(self):
                proj = MagicMock()

                def _q(*args, **kwargs):
                    calls.append(time.monotonic())
                    time.sleep(0.5)  # ≫ PROBE_TIMEOUT, ≪ the 20s allowance
                    return MagicMock(result_set=[[1]])

                proj.g.query.side_effect = _q
                return proj

            def graph_overview(self, section=None, **kwargs):
                return {"Point": 1}

        started = time.monotonic()
        result = monitoring.probe_db(SlowQuerySDK(), setup_timeout=20.0)
        elapsed = time.monotonic() - started
        assert calls, "the query phase was never reached"
        assert result["ok"] is False
        assert "probe timeout" in result["error"]
        assert "setup timeout" not in result["error"]  # the QUERY phase overran
        assert elapsed < 1.0, f"query inherited the allowance: {elapsed:.2f}s"

    def test_combined_budget_exhausted_in_setup_never_submits_the_query(
            self, monkeypatch):
        """#3143 review: in the COMBINED (platform) shape, a cold-start that
        consumes the whole budget must early-return WITHOUT submitting the
        query — the guard that keeps ``future.result`` from being handed a
        zero/negative timeout. Pinned by the observable: the query is never
        called."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 1.0)
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))
        # Deterministic discriminator: the guard's ONLY effect is that the query
        # is never SUBMITTED. Counting submits (setup=1, query=2) is exact,
        # whereas watching proj.g.query races with the abandoned worker thread.
        # #3062 port: the probe now submits BOTH phases to the shared
        # process-lifetime single-slot worker (``_probe_worker``), not a
        # per-call ``ThreadPoolExecutor`` — so count through that seam.
        submits = {"n": 0}
        real_worker = monitoring._probe_worker()

        class CountingWorker:
            def submit(self, fn):
                submits["n"] += 1
                return real_worker.submit(fn)

        monkeypatch.setattr(monitoring, "_probe_worker",
                            lambda: CountingWorker())

        class SetupHogSDK:
            def _get_proj(self):
                clock.t += 1.5  # overruns the whole shared budget
                proj = MagicMock()
                proj.g.query.return_value = MagicMock(result_set=[[1]])
                return proj

        result = monitoring.probe_db(SetupHogSDK())
        assert result["ok"] is False
        # The cold-start consumed the shared budget, so the QUERY never ran:
        # it carries the SETUP spelling (one spelling per phase, #3143 review
        # P2). "probe timeout" here would falsely claim the query was reached.
        assert result["error"] == "probe setup timeout after 1.0s"
        assert submits["n"] == 1, "the query was submitted past the deadline"

    def test_serve_health_handler_forwards_no_allowance(self, monkeypatch):
        """#3143 review: the standalone ``serve_health`` server is the third
        platform liveness caller. Its handler calls ``metrics()`` with NO
        arguments — pin that end-to-end, because a handler-level
        ``setup_timeout=probe_setup_timeout()`` would otherwise give the
        standalone liveness server a multi-second cold-start with the whole
        suite green."""
        import threading
        import urllib.request
        from http.server import HTTPServer

        from tortoise import auth

        monkeypatch.setattr(auth, "is_dev_mode", lambda: True)
        monitoring.register(FakeSDK(db_ok=True, graph_size=3))
        seen = {}
        real_probe_db = monitoring.probe_db

        def spy_probe_db(target, setup_timeout=None):
            seen["setup_timeout"] = setup_timeout
            return real_probe_db(target, setup_timeout=setup_timeout)

        monkeypatch.setattr(monitoring, "probe_db", spy_probe_db)
        server = HTTPServer(("127.0.0.1", 0), monitoring._Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/health"
            with urllib.request.urlopen(url, timeout=10) as resp:
                assert resp.status == 200
                body = json.loads(resp.read().decode())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert seen["setup_timeout"] is None, seen
        assert body["db"]["ok"] is True
        assert body["graph_size"] == 3

    def test_taxonomy_failure_is_recorded_not_raised(self):
        """#3143 review: post-fix, ``graph_size`` is newly reachable on large
        graphs. A reachable DB whose label COUNT raises must not surface as a
        crash — the report stays ok/0 and the failure is recorded in
        ``errors``, never raised.

        #3253: the per-call ``graph_size_error`` marker is the signal that now
        distinguishes this from a genuinely empty graph (the ``errors``
        counter is process-lifetime and needs a second call to diff)."""
        class TaxonomyBoomSDK(FakeSDK):
            def __init__(self):
                super().__init__(db_ok=True)

            def graph_overview(self, section=None, **kwargs):
                raise RuntimeError("count failed")

        monitoring._sdk = None
        baseline = monitoring.metrics(sdk=FakeSDK(db_ok=True, graph_size=1))
        result = monitoring.metrics(sdk=TaxonomyBoomSDK())
        assert result["status"] == "ok"
        assert result["db"]["ok"] is True
        assert result["graph_size"] == 0
        assert result["errors"] == baseline["errors"] + 1
        assert baseline["graph_size_error"] is None
        assert result["graph_size_error"] is not None

    #: The two "reachable graph reports ok" rows below assert that a cold
    #: start LONGER than the reachability budget still reports `ok`. They are a
    #: DISCRIMINATOR PAIR: what the assertion depends on is
    #: ``_COLD_START_S > _REACHABILITY_BUDGET_S`` (a tool that failed to opt into
    #: the setup allowance is bounded by the bare reachability budget —
    #: ``total_budget = PROBE_TIMEOUT`` when ``setup_timeout`` is None/0 — and
    #: times out on the cold start), never the absolute values. Measured, not
    #: assumed, for the pair below: the same 3.0 s cold start reports
    #: ``unknown``/``graph_size 0`` at ``setup_timeout=0`` and ``ok``/``9019`` at
    #: ``PROBE_SETUP_TIMEOUT``. The ABSOLUTE values are therefore
    #: sized by the SCHEDULING noise of the runner, not by the code's cost: this
    #: SDK's reachability query returns immediately, so a budget it cannot meet
    #: is measuring the machine. At 0.05 s the MCP row went RED on a CORRECT
    #: build in `test-slow (b)` (run 42531585230), and the job log is the
    #: evidence: ``{'db': {'ok': False, 'observed': True, 'latency_ms': 850.9,
    #: 'error': 'probe timeout after 0.05s'}, 'graph_size': 0}`` — ~800 ms of
    #: scheduling/slot stall inside the measured span against a 50 ms budget,
    #: so the reachability query never got its window (#3143's probe worker is a
    #: single process-lifetime thread, so it competes with the shard's other
    #: threads).
    _REACHABILITY_BUDGET_S = 1.0
    _COLD_START_S = 3.0

    def test_deep_setup_budget_reports_a_reachable_large_graph_ok(
            self, monkeypatch):
        """#3143 regression: with the MCP tool's setup allowance, a graph
        whose projection cold-start exceeds PROBE_TIMEOUT is reported
        reachable with its REAL graph_size — not degraded/0."""
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT",
                            self._REACHABILITY_BUDGET_S)
        result = monitoring.metrics(
            sdk=SlowColdStartSDK(delay=self._COLD_START_S, graph_size=9019),
            setup_timeout=monitoring.PROBE_SETUP_TIMEOUT,
        )
        assert result["status"] == "ok", result
        assert result["db"]["ok"] is True
        assert result["graph_size"] == 9019

    def test_mcp_tortoise_health_uses_the_deep_setup_budget(self, monkeypatch):
        """The fix is only real if the tool onboarding actually calls opts
        into the setup allowance — assert it at the MCP tool boundary.

        Hermetic: pin the knob (the tool resolves it at CALL time, so an
        ambient `.env`/shell value below the cold-start would fail this on
        correct code).
        """
        from tortoise import mcp_server
        from tortoise.mcp_auth import _transport_mode

        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT",
                            self._REACHABILITY_BUDGET_S)
        monkeypatch.setenv("TORTOISE_PROBE_SETUP_TIMEOUT", "20")
        monkeypatch.setattr(
            mcp_server, "_get_org_sdk",
            lambda: SlowColdStartSDK(delay=self._COLD_START_S,
                                     graph_size=9019))
        token = _transport_mode.set("http")
        try:
            result = mcp_server.tortoise_health()
        finally:
            _transport_mode.reset(token)
        assert result["status"] == "ok", result
        assert result["db"]["ok"] is True
        assert result["graph_size"] == 9019


class TestProbeQueueIsolation:
    """#3143 review P1: the shared #3062 probe slot must not charge its QUEUE
    WAIT to the reachability budget.

    The slot is deliberately ONE process-lifetime worker, so a probe can queue
    behind another probe's cold-start. ``Future.result(timeout=…)`` starts its
    clock at SUBMISSION, so before the fix a query queued behind a slow (or
    already-abandoned) cold-start spent the 1.5s reachability budget queued,
    timed out, and reported a REACHABLE graph ``degraded``/0 — the exact #3143
    symptom this PR exists to remove, surviving under concurrency. The
    unrebased head could not hit it (it used a per-call executor); the
    hand-port onto the shared slot introduced it.
    """

    def test_query_queued_behind_a_slow_setup_is_not_reported_degraded(
            self, monkeypatch):
        import threading

        # Tight reachability budget: a query whose queue wait is charged to it
        # fails long before the competing cold-start finishes.
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        setup_running = threading.Event()
        release_setup = threading.Event()

        proj = MagicMock()
        proj.g.query.return_value = MagicMock(result_set=[[1]])

        class CoordinatedSDK:
            """A reachable graph whose cold-start the test can hold open."""

            def _get_proj(self):
                setup_running.set()
                assert release_setup.wait(5.0), "test never released setup"
                return proj

            def graph_overview(self, section=None, **kwargs):
                return {"Point": 9019}

        holder: dict = {}

        def _call():
            holder["result"] = monitoring.metrics(
                sdk=CoordinatedSDK(), setup_timeout=20.0)

        caller = threading.Thread(target=_call, daemon=True)
        caller.start()
        try:
            assert setup_running.wait(5.0), "the cold-start never started"

            # While OUR cold-start holds the single slot, ANOTHER probe
            # submits. Its cold-start is FIFO-queued AHEAD of our query, so
            # when our setup returns the query has an occupied slot in front
            # of it (the #3143 P1 interleave). The 0.5s dwell leaves a wide
            # window for the caller thread to submit the query; the pre-fix
            # failure below is evidence the interleave actually happened.
            worker = monitoring._probe_worker()

            def _competing_cold_start():
                time.sleep(0.5)

            worker.submit(_competing_cold_start)
            release_setup.set()
            caller.join(15.0)
        finally:
            release_setup.set()
        assert not caller.is_alive(), "metrics() did not return"
        result = holder["result"]
        # The graph is reachable and `RETURN 1` is instant, so the ONLY way
        # this reports degraded/0 is the queue wait being charged to the
        # reachability budget.
        assert result["status"] == "ok", result
        assert result["db"]["ok"] is True, result
        assert result["graph_size"] == 9019

    def test_zero_leftover_with_a_free_slot_reports_the_reachable_graph(
            self, monkeypatch):
        """#3143 P1 (BOUNDARY, opposite pin): at EXACTLY zero leftover with a
        FREE slot, a REACHABLE graph must still be reported ``ok``.

        ``slot_wait_budget = max(0.0, setup_timeout - elapsed)`` is a FLOAT that
        clamps to exactly ``0.0`` when the cold-start finishes at/just past its
        allowance. Firing the guard on ``slot_wait_budget is not None`` rather
        than on truthiness turns that clamp into a false-FAIL: ``wait(0.0)``
        cannot let the worker run (the caller has not yielded the GIL, and a
        zero-timeout lock acquire does not yield), so a query submitted
        microseconds earlier is GUARANTEED to look un-started and the probe
        returns the setup spelling for a perfectly healthy, reachable graph —
        the #3143 symptom this branch exists to remove.

        Determinism: the probe clock is frozen and the cold-start advances it by
        EXACTLY the allowance, so the leftover is exactly ``0.0`` (not merely
        small). NOTHING is interposed ahead of the query, so the #3062 slot is
        FREE: as soon as the caller blocks in ``Future.result`` — which DOES
        release the GIL, unlike ``wait(0.0)`` — the worker runs the query and
        the REAL graph size is reported.

        The slot being free is what makes the zero leftover benign: with no
        queue there is no queue WAIT for the reachability budget to absorb, so
        the guard is not needed at all. (The occupied-slot counterpart, where
        the guard IS needed, is
        ``test_query_queued_behind_a_slow_setup_is_not_reported_degraded``.)
        """
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.4)
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))

        ALLOWANCE = 3.0
        ran: list[float] = []
        proj = MagicMock()

        def _q(*args, **kwargs):
            ran.append(1.0)
            return MagicMock(result_set=[[1]])

        proj.g.query.side_effect = _q

        class BoundarySDK:
            """A REACHABLE graph whose cold-start eats the WHOLE allowance."""

            def _get_proj(self):
                clock.t += ALLOWANCE  # leftover becomes exactly 0.0
                return proj

            def graph_overview(self, section=None, **kwargs):
                return {"Point": 9019}

        result = monitoring.metrics(sdk=BoundarySDK(), setup_timeout=ALLOWANCE)

        # THE DISCRIMINATOR: the slot is free, so the query RAN and the graph
        # is reachable with its real size. A guard that fires at a zero
        # leftover fails this same healthy probe with
        # "probe setup timeout after 3.0s" / degraded / graph_size 0.
        assert result["status"] == "ok", result
        assert result["db"]["ok"] is True, result
        assert result["db"]["error"] is None, result
        assert result["graph_size"] == 9019, result
        assert ran == [1.0], (
            "the reachability query never ran — a zero leftover must not fail "
            "a FREE-slot probe"
        )

    def test_queued_never_started_query_is_attributed_to_setup(
            self, monkeypatch):
        """#3143 review P2: a query that is QUEUED and never RAN is attributed
        to the SETUP phase — the query phase was never reached.

        The read of ``query_started`` in the ``TimeoutError`` handler resolves
        a genuine race: the single #3062 slot is occupied for the whole
        reachability budget, so the submitted ``_run_query`` never starts and
        ``Future.result`` times out with the event still CLEAR. The phase at
        fault is the wait for the slot, so the error must carry the SETUP
        spelling; "probe timeout after …" would falsely claim the query itself
        was reached and overran.

        Determinism — no wall-clock race:
        * the probe clock is frozen and ``_get_proj`` advances it by EXACTLY
          the cold-start allowance, so the slot-wait leftover is exactly
          ``0.0`` and the truthiness guard above the ``try`` cannot fire (a
          zero leftover must stay benign — the FREE-slot counterpart is
          ``test_zero_leftover_with_a_free_slot_reports_the_reachable_graph``);
        * the slot is occupied by a blocker QUEUED FROM INSIDE ``_get_proj``,
          i.e. put on the single slot's FIFO queue BEFORE the caller submits
          the query. FIFO order — not thread scheduling — guarantees the
          blocker runs first, so the query stays pending for the whole budget.
        """
        import threading

        query_budget = 0.05
        ALLOWANCE = 3.0
        clock = SimpleNamespace(t=0.0)
        monkeypatch.setattr(monitoring, "time", SimpleNamespace(
            monotonic=lambda: clock.t, sleep=lambda _s: None))

        release_slot = threading.Event()
        ran = {"query": 0}
        proj = MagicMock()

        def _q(*args, **kwargs):
            ran["query"] += 1
            return MagicMock(result_set=[[1]])

        proj.g.query.side_effect = _q

        worker = monitoring._probe_worker()

        class OccupiedSlotSDK:
            """A reachable graph whose cold-start QUEUES a blocker ahead of
            the query, occupying the single probe slot for the budget."""

            def _get_proj(self):
                clock.t += ALLOWANCE  # leftover becomes exactly 0.0
                # Queued from INSIDE the slot, so it precedes the caller's
                # query submission in the single slot's FIFO order.
                worker.submit(lambda: release_slot.wait(5.0))
                return proj

        try:
            ok, error, transient, observed = monitoring._probe_once(
                OccupiedSlotSDK(), timeout=query_budget,
                setup_timeout=ALLOWANCE)

            assert ok is False, (ok, error)
            # THE DISCRIMINATOR: the query never started, so the SETUP phase
            # owns the error. The pre-fix fall-through spelled it
            # "probe timeout after 0.05s" (a query that overran).
            assert error == (
                f"{monitoring._PROBE_SETUP_TIMEOUT_MSG}{ALLOWANCE}s"), error
            assert error == "probe setup timeout after 3.0s", error
            assert "probe timeout after" not in error, error
            assert transient is False, transient
            # #3683: and the probe never OBSERVED anything, so the report is
            # the documented `unknown`, never a false `degraded`.
            assert observed is False, observed
            assert ran["query"] == 0, (
                "the queued query RAN — the blocker did not hold the slot")
        finally:
            # Release the blocker, then flush the abandoned query submission so
            # the process-lifetime worker is idle for the next test.
            release_slot.set()
        worker.submit(lambda: None).result(timeout=5.0)


class TestProbeSetupBudgetIntegration:
    """#3143 at the REAL-projection layer — the issue's integration surface.

    The pure-unit class above uses a stub; this one forces the #3143 shape on a
    real FalkorProjection: real connect + `_ensure_indexes()` cold-start, real
    `RETURN 1`, real `taxonomy()` label counts. Only the cold-start TIMING is
    approximated (a sleep) — the measured real cost is graph-size dependent
    (~28 sequential round trips; 229ms on a 3,000-node server graph vs 0.7ms
    for `RETURN 1`), which a unit test cannot reproduce without a large graph.

    This class also PINS the deliberate divergence the fix creates on a
    reachable-but-slow graph: `/health` (tight shared budget) says degraded for
    the #1384 fast-degrade contract, while the on-demand `tortoise_health`
    tool says ok. That is the intended new contract, not an accident. NOTE it
    does NOT satisfy #3143's Indicator 2 ("`tortoise_health` and `/health`
    agree on the same instance within one probe cycle") — the two surfaces
    deliberately DIVERGE here, and that indicator is descoped to #3243. What
    this pins is narrower: the tool's verdict about the graph (reachable, with
    its real graph_size) is no longer a false degraded/0.
    """

    def test_real_projection_slow_cold_start_ok_with_real_graph_size(
            self, sdk_factory, monkeypatch):
        sdk = sdk_factory()
        proj = sdk._get_proj()
        proj.g.query("MERGE (p:Point {id:'3143-p1'}) SET p.pointKind='fact'")
        real_size = sum(sdk.graph_overview("taxonomy").values())
        assert real_size > 0

        # The cold-start overruns the liveness budget; the graph answers fine.
        def slow_cold_start():
            time.sleep(0.2)
            return proj

        monkeypatch.setattr(sdk, "_get_proj", slow_cold_start, raising=False)
        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)

        tight = monitoring.probe_db(sdk)  # platform liveness shape — unchanged
        assert tight["ok"] is False
        assert "setup timeout" in tight["error"]

        result = monitoring.metrics(
            sdk=sdk, setup_timeout=monitoring.PROBE_SETUP_TIMEOUT)
        assert result["status"] == "ok", result
        assert result["db"]["ok"] is True
        # The REAL taxonomy count, not a stub attribute — and this is the
        # unbudgeted round-trip documented on monitoring.metrics().
        assert real_size > 0
        assert result["graph_size"] == real_size
        # Issue #3143's third leg: the agent's diagnostic fallback
        # (tortoise_status → sdk.status()) must agree with the health report.
        assert sdk.graph_overview("status")["total_entities"] == result["graph_size"]


class TestRecordFunctions:
    """record_* function tests."""

    def test_record_ingest_sets_timestamp(self):
        monitoring._last_ingest = None
        monitoring.record_ingest()
        assert monitoring._last_ingest is not None
        assert monitoring._last_ingest > 0

    def test_record_error_increments(self):
        before = _counter_value(monitoring.ERROR_COUNT)
        monitoring.record_error()
        monitoring.record_error()
        assert _counter_value(monitoring.ERROR_COUNT) == before + 2

    def test_record_cost_sets_the_allocation_idempotently(self):
        """#4493: ``TEAM_COST`` is a Gauge and ``record_cost`` SETS.

        The old contract was ``.inc`` on a Counter — cumulative, and with no
        production caller the series could never move off 0. The per-team cost
        figure is a recurring ALLOCATION recomputed on every refresh, so it can
        go down at a period rollover: Prometheus' rule is "if the value can go
        down, it is a gauge", and a set is the only shape that is idempotent
        across refreshes (an increment would double-count on every tick).

        Note ``team_cost_cents()`` reads the Gauge's BARE sample name — the
        ``_counter_value`` helper filters ``_total`` and would read every Gauge
        as 0, the exact dead-hook signature this metric was rescued from.
        """
        monitoring.clear_team_cost()
        try:
            monitoring.record_cost("org-a", 150)
            monitoring.record_cost("org-a", 50)   # replaces — never accumulates
            monitoring.record_cost("org-b", 75)
            monitoring.record_cost("org-c", -5)   # clamped — never a credit

            assert monitoring.team_cost_cents() == {
                "org-a": 50, "org-b": 75, "org-c": 0,
            }
        finally:
            monitoring.clear_team_cost()


class TestMetricsEndpoint:
    """Prometheus /metrics endpoint content tests."""

    def test_generate_latest_includes_counters(self):
        """Prometheus text output includes our custom counters."""
        from prometheus_client import generate_latest
        body = generate_latest()
        assert b"tortoise_requests_total" in body
        assert b"tortoise_errors_total" in body

    def test_generate_latest_exposes_the_team_cost_gauge_as_a_bare_sample(self):
        """#4493: the per-team cost family is a GAUGE, so its sample name
        carries no ``_total`` suffix.

        The previous assertion — ``b"..._cents{" in body or b"..._cents " in
        body`` — could NEVER fail: the ``# TYPE tortoise_team_cost_cents
        gauge`` comment line satisfies the second disjunct, and the OLD
        Counter's ``..._cents_total`` sample satisfied it too. Record a value
        and assert the real bare-sample line, and that no counter-shaped
        sample exists.
        """
        from prometheus_client import generate_latest
        monitoring.clear_team_cost()
        try:
            monitoring.record_cost("t", 7)
            body = generate_latest()
        finally:
            monitoring.clear_team_cost()
        assert b'tortoise_team_cost_cents{team="t"} 7' in body, body
        assert b"tortoise_team_cost_cents_total" not in body


class TestProbeWorkerNoLeak:
    """#2850: a hung probe must never leak a thread per call.

    The pre-fix ``_probe_once`` built a fresh ``ThreadPoolExecutor`` per probe
    and abandoned its worker with ``shutdown(wait=False)`` — a black-holed
    FalkorDB leaked one OS thread (and the never-closed DB connection the
    abandoned call held) on EVERY health check. This is the exact regression
    test for the mechanism that made Fly see CHECKS 0/1 while the process was
    still serving localhost.
    """

    def test_hung_probe_does_not_leak_a_thread_per_call(self, monkeypatch):
        import threading
        import time

        class HungSDK:
            def _get_proj(self):
                time.sleep(600)  # black-holed connect — never returns
                raise AssertionError("unreachable")

        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        monitoring._reset_probe_worker()
        before = sum(1 for t in threading.enumerate() if t.is_alive())
        for _ in range(8):
            result = monitoring.probe_db(HungSDK())
            assert result["ok"] is False
        after = sum(1 for t in threading.enumerate() if t.is_alive())
        # Old shape: +8 (one ThreadPoolExecutor worker per call). New shape:
        # at most the single shared daemon probe worker.
        # #3683: this is a COUNT of threads, which is only a PROXY for the real
        # property (one pool, created once, eagerly, with a FIXED width and a
        # bounded backlog, so hung calls queue instead of spawning). At
        # ``workers > 1`` the constant below would have to be the width, or a
        # correct change would fail here with a "threads leaked" message. The
        # real property is pinned separately by
        # ``test_same_worker_recovers_after_a_released_hang``.
        assert after - before <= 1, (
            f"{after - before} threads leaked for 8 hung probes — "
            "per-call ThreadPoolExecutor regressed")

    def test_same_worker_recovers_after_a_released_hang(self, monkeypatch):
        """#3683: the property behind the count above — ONE pool, created
        once, serves the next call after a hang is released, with NO
        ``_reset_probe_worker()``. This is what must hold at any width; a
        count assertion alone cannot tell a fixed-width pool from a leak."""
        import threading
        import time

        release = threading.Event()

        class ReleaseSDK:
            def _get_proj(self):
                release.wait(5.0)
                proj = MagicMock()
                proj.g.query.return_value = MagicMock(result_set=[[1]])
                return proj

            def graph_overview(self, section=None, **kwargs):
                return {"Point": 3}

        monkeypatch.setattr(monitoring, "PROBE_TIMEOUT", 0.05)
        monitoring._reset_probe_worker()
        assert monitoring.probe_db(ReleaseSDK())["ok"] is False  # times out
        release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if monitoring.probe_db(ReleaseSDK())["ok"] is True:
                break
            time.sleep(0.02)
        else:
            raise AssertionError(
                "the shared probe worker never recovered — a reset was needed, "
                "so the pool is not the process-lifetime worker it claims")


class TestHealthProbe:
    """#2850: single-flight, hard-bounded coordinator read by /health."""

    @staticmethod
    def _hang(calls):
        def _fn():
            calls["n"] += 1
            import time
            time.sleep(600)
            return {"ok": True, "latency_ms": 0.0, "error": None}
        return _fn

    def test_returns_within_bound_when_probe_hangs_forever(self):
        """A probe that NEVER returns must not stop run() from returning.

        Pre-fix /health rode the shared asyncio default executor and could
        queue behind saturated workers; the coordinator never touches that
        pool and bounds itself at ``timeout``.
        """
        calls = {"n": 0}
        probe = monitoring.HealthProbe(self._hang(calls), timeout=0.25,
                                       stale_after=30.0)
        import asyncio
        import time

        start = time.monotonic()
        result = asyncio.run(probe.run())
        elapsed = time.monotonic() - start
        assert result["ok"] is False
        assert elapsed < 1.0, f"run() took {elapsed:.2f}s — not hard-bounded"
        assert probe.info()["in_flight"] is True

    def test_concurrent_reads_coalesce_onto_one_probe(self):
        calls = {"n": 0}
        probe = monitoring.HealthProbe(self._hang(calls), timeout=0.3,
                                       stale_after=30.0)
        import asyncio
        import time

        async def _fan_out():
            start = time.monotonic()
            results = await asyncio.gather(*[probe.run() for _ in range(8)])
            return results, time.monotonic() - start

        results, elapsed = asyncio.run(_fan_out())
        assert calls["n"] == 1, (
            f"{calls['n']} probes ran for 8 concurrent reads — not coalesced")
        assert elapsed < 1.0
        assert all(r["ok"] is False for r in results)

    def test_repeated_reads_do_not_accumulate_threads(self):
        """30 sequential health checks against a wedged DB must not grow
        threads (the 15s-interval checker during the incident)."""
        import asyncio
        import threading

        calls = {"n": 0}
        probe = monitoring.HealthProbe(self._hang(calls), timeout=0.05,
                                       stale_after=30.0)

        async def _repeat():
            for _ in range(30):
                await probe.run()

        before = sum(1 for t in threading.enumerate() if t.is_alive())
        asyncio.run(_repeat())
        after = sum(1 for t in threading.enumerate() if t.is_alive())
        assert calls["n"] == 1, f"{calls['n']} probes — reads accumulated work"
        assert after - before <= 1, f"{after - before} threads accumulated"

    def test_wedged_probe_reports_degraded_once_stale(self):
        import asyncio
        import time

        calls = {"n": 0}
        probe = monitoring.HealthProbe(self._hang(calls), timeout=0.05,
                                       stale_after=0.15, max_supersedes=0)
        first = asyncio.run(probe.run())
        assert first["ok"] is False
        time.sleep(0.16)
        stale = asyncio.run(probe.run())
        assert stale["ok"] is False
        assert "in flight" in stale["error"] or "stale" in stale["error"]

    def test_supersede_is_capped(self):
        """A permanent wedge may start at most max_supersedes extra workers."""
        import asyncio
        import time

        calls = {"n": 0}
        probe = monitoring.HealthProbe(self._hang(calls), timeout=0.05,
                                       stale_after=0.05, max_supersedes=2)
        for _ in range(6):
            asyncio.run(probe.run())
            time.sleep(0.06)
        assert calls["n"] <= 1 + 2, f"supersede cap breached: {calls['n']} probes"
        assert probe.info()["supersedes"] <= 2

    def test_supersede_budget_resets_after_a_live_completion(self):
        """#2850: ``_run`` resets ``_supersedes`` to 0 on a live completion.

        The reset is load-bearing for the layered-timeout rationale: the cap
        bounds ONE wedge EPISODE, not the process lifetime. Delete
        ``self._supersedes = 0`` in ``HealthProbe._run`` and this test fails —
        the counter would stay exhausted after the first episode, so a SECOND
        wedge could never be superseded.

        ``timeout`` is deliberately 1.0s, NOT a value close to
        ``stale_after``: the live completion is served by a freshly started
        daemon thread, so a tight bound races the SCHEDULER rather than the
        logic (measured 83% failure under load at timeout=0.05, always on
        "the live completion was not served"). Staleness is still driven by
        the small ``stale_after``, so this costs ~1s per wedged call, not
        fidelity.
        """
        import asyncio
        import time

        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            if calls["n"] in (1, 3, 4):  # generations that wedge forever
                time.sleep(600)
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, timeout=1.0, stale_after=0.05,
                                       max_supersedes=1)
        # Episode 1: wedge generation 1, supersede it with generation 2, which
        # COMPLETES (the live completion that must reset the counter).
        assert asyncio.run(probe.run())["ok"] is False
        time.sleep(0.06)
        assert asyncio.run(probe.run())["ok"] is True, (
            "the live completion was not served")
        assert probe.info()["supersedes"] == 0, (
            "a live completion must reset the supersede counter")
        # Episode 2: a fresh wedge must be able to reach the cap AGAIN.
        time.sleep(0.06)
        asyncio.run(probe.run())  # starts generation 3 (wedged)
        time.sleep(0.06)
        asyncio.run(probe.run())  # supersedes it with generation 4
        assert calls["n"] == 4, (
            f"only {calls['n']} probe generations ran — the supersede budget did "
            "not reset, so the second wedge episode could never supersede")
        assert probe.info()["supersedes"] == 1

    def test_healthy_probe_returns_result_immediately(self):
        import asyncio

        probe = monitoring.HealthProbe(
            lambda: {"ok": True, "latency_ms": 1.0, "error": None}, timeout=1.0)
        result = asyncio.run(probe.run())
        assert result == {"ok": True, "latency_ms": 1.0, "error": None}
        assert probe.info()["in_flight"] is False

    # ── #2850 round-3 review P2: /health must not probe per read ──

    def test_snapshot_does_not_start_a_probe_per_read(self):
        """``/health`` is a SKIP_AUTH route and calls ``snapshot()`` on every
        request. ``begin()`` used to start a fresh probe as soon as the previous
        finished, so the read path amplified into one DB ``RETURN 1`` per
        request and duplicated the background refresher."""
        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, refresh_budget=30.0)
        assert probe.wait()["ok"] is True
        assert calls["n"] == 1
        for _ in range(50):
            assert probe.snapshot()["ok"] is True
        assert calls["n"] == 1, f"/health read amplified to {calls['n']} DB probes"

    def test_snapshot_self_heals_a_dead_refresher_once_stale(self):
        """The self-heal survives — a dead refresher is still recovered, just
        no sooner than the refresh budget (one probe, not one per read)."""
        import time

        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, refresh_budget=0.3)
        assert probe.wait()["ok"] is True
        assert calls["n"] == 1
        probe.snapshot()  # within budget: no new probe
        assert calls["n"] == 1
        time.sleep(0.35)
        probe.snapshot()  # budget exceeded: self-heal starts one
        deadline = time.monotonic() + 2.0
        while calls["n"] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls["n"] == 2, "a dead refresher was never recovered"

    def test_refresh_budget_callable_is_resolved_live_not_frozen(self):
        """Round-4 review P2: the self-heal gate must follow the refresher's
        RESOLVED period. ``_HEALTH_PROBE`` passes ``_health_probe_interval``
        (a callable) because the operator can set that period anywhere in
        0.5-15s; a frozen float would gate on the import-time default."""
        budget = {"s": 10.0}
        probe = monitoring.HealthProbe(
            lambda: {"ok": True, "latency_ms": 1.0, "error": None},
            refresh_budget=lambda: budget["s"])
        assert probe._refresh_budget_now() == 10.0
        budget["s"] = 15.0
        assert probe._refresh_budget_now() == 15.0, (
            "a callable refresh budget was frozen at first read")

    def test_refresh_budget_callable_failure_falls_back(self):
        """A broken callable must not break the unauthenticated /health read."""
        def _boom():
            raise RuntimeError("nope")

        probe = monitoring.HealthProbe(
            lambda: {"ok": True, "latency_ms": 1.0, "error": None},
            refresh_budget=_boom)
        assert probe._refresh_budget_now() == monitoring.PROBE_STALE_AFTER

    # ── #2850 review P1: readiness must not serve a pre-outage verdict ──

    def test_fresh_only_fails_closed_when_the_budget_expires(self):
        """The readiness fail-open the review caught.

        Prime the coordinator with a completed ``ok: True``, then wedge the
        probe. Without ``fresh_only`` the budget-expiry branch returned
        ``_view_locked()`` — the pre-outage verdict, still inside the 30s
        ``stale_after`` window — so /health/ready answered 200 "connected"
        for seconds after the plane died.
        """
        import asyncio
        import time

        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "latency_ms": 1.0, "error": None}
            time.sleep(600)  # black-holed plane: never returns
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, timeout=0.15, stale_after=30.0,
                                       fresh_only=True)
        assert asyncio.run(probe.run())["ok"] is True
        second = asyncio.run(probe.run())
        assert second["ok"] is False, (
            "fresh_only served the completed pre-outage verdict")
        assert "fail" in second["error"] or "old" in second["error"]

    def test_fresh_only_wait_fails_closed_too(self):
        import time

        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "latency_ms": 1.0, "error": None}
            time.sleep(600)
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, timeout=0.15, stale_after=30.0,
                                       fresh_only=True)
        assert probe.wait()["ok"] is True
        assert probe.wait()["ok"] is False

    def test_default_mode_still_serves_last_known_good(self):
        """/health keeps the documented "stale but honest" fallback."""
        import asyncio
        import time

        calls = {"n": 0}

        def _fn():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": True, "latency_ms": 1.0, "error": None}
            time.sleep(600)
            return {"ok": True, "latency_ms": 1.0, "error": None}

        probe = monitoring.HealthProbe(_fn, timeout=0.1, stale_after=30.0)
        assert asyncio.run(probe.run())["ok"] is True
        # NOT fresh_only: the last completed result is still inside
        # stale_after, so /health is allowed to report it.
        assert asyncio.run(probe.run())["ok"] is True


@pytest.fixture(autouse=True)
def _clean_heartbeat_and_listeners():
    """#2850: the loop heartbeat, the in-flight gauge and the ``/healthz``
    listener are process-global (the listener is process-lifetime BY DESIGN).
    Keep each test starting from "never ticked"/"no work in flight" and leave
    no listener bound behind."""
    monitoring._reset_heartbeat()
    monitoring._reset_workload()
    # #12477: the recent-breach window and the registered data-plane verdict
    # reader are process-global too, and a breach left by one test would make
    # the next test's "the door is healthy" assertion red for the wrong reason.
    monitoring.reset_wait_bound_breach_window()
    monitoring.set_dataplane_verdict_source(None)
    yield
    monitoring._reset_heartbeat()
    monitoring._reset_workload()
    monitoring.reset_wait_bound_breach_window()
    monitoring.set_dataplane_verdict_source(None)
    monitoring.stop_health_listener()


# ═══════════════════════════════════════════════════════════════════════════
# #2850 — event-loop heartbeat, dedicated /healthz listener, stall watchdog
# ═══════════════════════════════════════════════════════════════════════════


def _http_get(port: int, path: str = "/healthz", host: str = "127.0.0.1"):
    """Raw GET against the dedicated listener; returns ``(status, body)``."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestLoopHeartbeat:
    """The liveness signal has to be produced BY the loop (#2850 item 3)."""

    def test_never_ticked_is_stale_not_healthy(self):
        """Fail-closed: no evidence of liveness must never read as live."""
        monitoring._reset_heartbeat()
        assert monitoring.loop_heartbeat_age() is None
        assert monitoring.loop_is_stale() is True
        info = monitoring.loop_heartbeat_info()
        assert info["loop_age_ms"] is None
        assert info["loop_stale"] is True
        assert info["loop_ticks"] == 0

    def test_fresh_tick_is_not_stale(self):
        import time

        monitoring.heartbeat_record()
        assert monitoring.loop_heartbeat_age() < 1.0
        assert monitoring.loop_is_stale() is False
        assert monitoring.loop_heartbeat_info()["loop_stale"] is False
        assert monitoring.loop_heartbeat_info()["loop_ticks"] == 1
        # A tick in the past crosses the threshold.
        monitoring.heartbeat_record(at=time.monotonic() - monitoring.LOOP_STALE_AFTER - 1.0)
        assert monitoring.loop_is_stale() is True

    def test_heartbeat_task_ticks_the_loop_and_stops_when_it_is_blocked(self):
        """Two halves of the same claim: the task proves the loop RAN, and it
        stops advancing the moment the loop cannot run (a synchronous block),
        which is exactly what /healthz and the watchdog consume."""
        import asyncio
        import contextlib
        import time

        async def _run() -> tuple[int, int, int]:
            task = asyncio.get_running_loop().create_task(
                monitoring.loop_heartbeat_task(0.02))
            await asyncio.sleep(0.2)
            ticks = monitoring.heartbeat_read()[1]
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            before = monitoring.heartbeat_read()[1]
            time.sleep(0.25)  # synchronous block: the loop cannot schedule
            return ticks, before, monitoring.heartbeat_read()[1]

        ticks, before, after = asyncio.run(_run())
        assert ticks >= 2, f"heartbeat task did not tick (ticks={ticks})"
        assert after == before, "a blocked loop must not advance the heartbeat"

    def test_heartbeat_uses_monotonic_not_wall_clock(self):
        """Pins the documented clock choice (#2850 item 3). systemd's
        WatchdogSec and Erlang's ``heart`` both false-trigger on a wall-clock
        step (NTP/suspend); ``time.time`` must not appear on this path."""
        import inspect

        src = "".join(inspect.getsource(f) for f in (
            monitoring.heartbeat_record,
            monitoring.loop_heartbeat_age,
            monitoring.loop_heartbeat_task,
        ))
        assert "time.monotonic()" in src
        assert "time.time(" not in src


class TestDaemonWorker:
    """#2850: blocking work that must not occupy (or hold open) the default pool."""

    def test_runs_blocking_call_on_a_daemon_thread(self):
        import asyncio
        import threading

        result = asyncio.run(
            monitoring.run_on_daemon_worker(lambda: 42, name="test-daemon-worker"))
        assert result == 42
        assert any(t.name == "test-daemon-worker" and t.daemon
                   for t in threading.enumerate()), \
            "named worker thread is not a daemon"

    def test_wedged_worker_does_not_block_loop_shutdown(self):
        """The reason ``to_thread`` is wrong for the sweeps: ``asyncio.run``
        calls ``loop.shutdown_default_executor()``, which JOINS every
        default-executor worker — a call blocked on a black-holed socket would
        hold uvicorn's process shutdown open. A daemon worker is abandonable.
        """
        import asyncio
        import contextlib
        import time

        async def _run() -> float:
            async def _call():
                return await monitoring.run_on_daemon_worker(
                    lambda: time.sleep(30), name="test-daemon-wedge")

            task = asyncio.get_running_loop().create_task(_call())
            await asyncio.sleep(0.1)
            start = time.monotonic()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            return time.monotonic() - start

        start = time.monotonic()
        cancel_latency = asyncio.run(_run())
        total = time.monotonic() - start
        assert cancel_latency < 1.0, f"cancel took {cancel_latency:.2f}s"
        assert total < 2.0, (
            f"asyncio.run took {total:.2f}s — it joined a wedged worker "
            "(this is what the shared default executor would do)")


class TestHealthzListener:
    """#2850 item 4: the dedicated, off-loop liveness port."""

    @pytest.fixture(autouse=True)
    def _isolated_verdict_inputs(self):
        """The listener's verdict reads REGISTERED readers, so they must be clean.

        #12477 review round 6 (measured): running this file after
        `test_transport_wait_bound.py` left a served-progress reader registered,
        which switches the wedge term from ``stale`` to ``stale AND demand AND
        no_serve`` — and an idle box then answers 200, so three stale-loop tests
        failed on COLLECTION ORDER alone. The same isolation the rest of this file
        already has for the refusal window, for the three inputs the verdict now
        also reads.

        ⛔ FOUR INPUTS, NOT THREE (#12482 measured). The wedge term ALSO reads
        ``heartbeat_task_is_dead()``, which follows the process-global task
        ``note_heartbeat_task`` records — and that global is the fourth input, which
        this fixture did not reset. `hosted_api._start_liveness` records the real
        ticker and `_stop_liveness` CANCELS it without clearing the global, so any
        earlier test that boots the app through a ``TestClient`` leaves a
        **cancelled** ticker recorded; a cancelled ticker correctly means "cannot
        tick", so ``heartbeat_task_is_dead()`` is True and the wedge term is
        DISARMED for the rest of the process. Measured: `tests/test_dr_endpoints.py`
        followed by this file fails
        `test_the_wedge_term_fires_when_nothing_has_been_served_either` and
        `test_a_raising_served_reader_is_unevidenced_not_healthy` — both answer 200
        with ``"loop_stale": true, "reasons": []`` instead of 503 /
        ``["loop-not-serving"]`` — while this file ALONE passes 219/219 and the pair
        with the reset restored passes 341/341. That is the exact COLLECTION-ORDER
        class the paragraph above records, one input further on.
        `TestStallWatchdog._isolated_ticker` below already resets this global for the
        same reason and its docstring PREDICTED this failure ("a hosted-API test
        leaving a cancelled one behind would disarm the ceiling in a later test");
        the listener class needs it too. Reset on the way IN and OUT, like every
        other input here — a fake or cancelled ticker must leak in neither
        direction.
        """
        monitoring._reset_heartbeat_task()
        monitoring.set_served_progress_source(None)
        monitoring.set_dataplane_verdict_source(None)
        monitoring.reset_wait_bound_breach_window()
        yield
        monitoring._reset_heartbeat_task()
        monitoring.set_served_progress_source(None)
        monitoring.set_dataplane_verdict_source(None)
        monitoring.reset_wait_bound_breach_window()

    def test_default_target_is_the_fixed_contract(self, monkeypatch):
        """Port 9090 on 0.0.0.0 — another agent wires the Fly check to it."""
        monkeypatch.delenv("TORTOISE_HEALTHZ_PORT", raising=False)
        monkeypatch.delenv("TORTOISE_HEALTHZ_BIND", raising=False)
        assert monitoring.HEALTHZ_PORT == 9090
        assert monitoring.HEALTHZ_BIND == "0.0.0.0"
        assert monitoring.resolve_healthz_target() == ("0.0.0.0", 9090)
        # env overrides win (tests/self-host)
        monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", "8123")
        monkeypatch.setenv("TORTOISE_HEALTHZ_BIND", "127.0.0.1")
        assert monitoring.resolve_healthz_target() == ("127.0.0.1", 8123)
        # an explicit argument wins over env
        assert monitoring.resolve_healthz_target(port=1, bind="10.0.0.1") == ("10.0.0.1", 1)

    def test_returns_200_when_the_loop_is_fresh(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        assert server is not None
        monitoring.heartbeat_record()
        status, body = _http_get(server.server_address[1])
        assert status == 200, body
        payload = json.loads(body)
        assert payload["status"] == "ok"
        assert payload["loop_stale"] is False
        assert payload["loop_age_ms"] >= 0

    def test_returns_503_when_the_heartbeat_is_stale(self):
        """#2850 item 4 — the stated requirement: 503 when the loop is stale."""
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        status, body = _http_get(server.server_address[1])
        assert status == 503, body
        payload = json.loads(body)
        assert payload["status"] == "stale"
        assert payload["loop_stale"] is True

    def test_returns_503_when_the_heartbeat_never_ticked(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring._reset_heartbeat()
        status, _ = _http_get(server.server_address[1])
        assert status == 503

    def test_a_stale_loop_reports_503_even_with_work_in_flight(self):
        """#12477: an in-flight request is NOT evidence of progress.

        This INVERTS the round-3 "STALE **AND** IDLE" rule this class used to
        pin, and the inversion is the fix. That rule could not see the wedge it
        existed for: a wedged app holds an open ``GET /mcp`` SSE stream, so
        ``workload_idle`` is FALSE by construction DURING the wedge. Measured
        twice on the deployed app with this predicate in place:

          * 2026-11-02 (`#10585`): 97 min wedged, ``loop_lag_max_ms`` 696164,
            machine reporting ``2/2 checks passing``;
          * 2026-11-13 (`#12477`): 30–45 s timeouts on every data request,
            ``wait_bound_breaches.rest`` climbing, again ``2/2 checks passing``.

        ``#10585`` settled the reasoning one module over: "a request in flight
        does NOT stop the loop ticking — it awaits, releasing the loop; only a
        BLOCKED loop stops it. So 'in flight' is not evidence of progress. A
        TICK is." The tick is exactly what is missing here.

        The de-registration fear that motivated the conjunct was also wrong
        about THIS check: Fly's proxy ignores top-level checks for routing (the
        routing check is the TCP one), so a red here fails a deploy health wait
        and shows in ``flyctl checks list`` — it cannot take the machine out of
        service. ``workload_idle`` stays in the payload as a diagnostic.
        """
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        monitoring.workload_enter()
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.workload_exit()
        assert status == 503, body
        payload = json.loads(body)
        assert payload["status"] == "stale"
        assert payload["loop_stale"] is True
        assert payload["workload_idle"] is False
        # no served-progress reader is registered in this test, so the evidence
        # is the missing TICK and the reason says exactly that
        assert payload["reasons"] == ["loop-stale"]

    def test_a_registered_served_counter_joins_the_tick_in_the_wedge_verdict(self):
        """#10892's decision, applied to THIS check: a tick is not a SERVE.

        #10892 recorded (OVERRIDES, on that issue) that a liveness answer must
        not be built on a gauge the loop itself writes. The tick therefore no
        longer decides alone once the app registers its served-request counter:
        a stale tick is a wedge only when something is WAITING to be served and
        nothing HAS been served for longer than any on-loop operation takes.

        Inverting the previous case (stale tick, work in flight, but a request
        served a moment ago) must read HEALTHY: that is a busy loop, not a
        wedged one, and it is exactly the false red the removed `AND idle`
        conjunct was trying to prevent — now prevented by evidence instead of by
        a veto that is false by construction during the real wedge.
        """
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        monitoring.workload_enter()
        monitoring.set_served_progress_source(
            lambda: {"last_served_age_s": 0.4, "served": 41})
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_served_progress_source(None)
            monitoring.workload_exit()
        assert status == 200, body
        payload = json.loads(body)
        assert payload["reasons"] == []
        assert payload["loop_stale"] is True  # still REPORTED, as a diagnostic
        assert payload["served"]["last_served_age_s"] == 0.4

    def test_the_wedge_term_fires_when_nothing_has_been_served_either(self):
        """Same stale tick, same demand, but no serve inside the window -> 503."""
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        monitoring.workload_enter()
        monitoring.set_served_progress_source(
            lambda: {"last_served_age_s": monitoring.LOOP_STALE_AFTER + 30.0,
                     "served": 7})
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_served_progress_source(None)
            monitoring.workload_exit()
        assert status == 503, body
        payload = json.loads(body)
        assert payload["reasons"] == ["loop-not-serving"]

    def test_a_raising_served_reader_is_unevidenced_not_healthy(self):
        """No measured progress is not progress (#4034)."""
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        monitoring.workload_enter()
        monitoring.set_served_progress_source(
            lambda: (_ for _ in ()).throw(RuntimeError("counter gone")))
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_served_progress_source(None)
            monitoring.workload_exit()
        assert status == 503, body
        payload = json.loads(body)
        assert payload["reasons"] == ["loop-not-serving"]
        assert "counter gone" in (payload["served"]["error"] or "")

    def test_a_dead_ticker_is_stale_but_never_wedged(self):
        """#2850: a ticker that cannot tick is NOT a wedge — the ``/healthz`` rule.

        Every other test in this class now runs with the ticker CLEARED (the
        fixture's ``_reset_heartbeat_task()`` on both arms, above — landed by
        `#12482`, which is where the note at the top of this class lives), because
        ``None`` means "nothing instrumented" and that is the state most of them
        measure. That leaves the guard's
        ``not heartbeat_task_is_dead()`` conjunct unreachable from this whole
        class: delete the conjunct and every other test here still passes, while
        a process whose ticker died would begin answering 503 and fail its own
        deploy health wait.

        So this test arranges the disarmed state ON PURPOSE: the same stale tick,
        the same demand and the same unserved registered reader as
        ``test_the_wedge_term_fires_when_nothing_has_been_served_either`` — plus a
        DEAD ticker, which alone flips 503 to 200. Staleness is still REPORTED
        (``loop_stale``), which is exactly the shape #2850 asked for: describe the
        state, never act on a ticker that cannot produce another tick.
        """
        import time

        class _DeadTicker:
            """The two methods ``heartbeat_task_is_dead`` reads
            (``cancelled``, ``done``), plus the ``add_done_callback``
            registration ``note_heartbeat_task`` performs."""

            def cancelled(self):
                return True

            def done(self):
                return True

            def add_done_callback(self, cb):
                self.cb = cb

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record(
            at=time.monotonic() - (monitoring.LOOP_STALE_AFTER + 2.0))
        monitoring.workload_enter()
        monitoring.set_served_progress_source(
            lambda: {"last_served_age_s": monitoring.LOOP_STALE_AFTER + 30.0,
                     "served": 7})
        monitoring.note_heartbeat_task(_DeadTicker())
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_served_progress_source(None)
            monitoring._reset_heartbeat_task()
            monitoring.workload_exit()
        assert status == 200, body
        payload = json.loads(body)
        assert payload["status"] == "ok"
        assert payload["reasons"] == []
        assert payload["loop_stale"] is True   # REPORTED, never acted on

    def test_a_failed_data_plane_reports_503_while_the_loop_is_fine(self):
        """#12477 acceptance (2): the check fails when the DATA PLANE fails.

        Injected, not asserted: the reader the app registers at startup is
        replaced with one that reports ``failed`` (the shape
        ``hosted_api._liveness_dataplane_verdict`` produces for a fresh probe
        result whose ``ok`` is false). The loop heartbeat is FRESH, so the only
        term that can make this 503 is the dependency — which is the whole
        point: before this, a dead data plane behind a ticking loop reported
        ``2/2 checks passing``.
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        monitoring.set_dataplane_verdict_source(
            lambda: {"state": "failed",
                     "detail": {"reason": "probe-reports-not-ok"},
                     "error": None})
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_dataplane_verdict_source(None)
        assert status == 503, body
        payload = json.loads(body)
        assert payload["status"] == "unhealthy"
        assert payload["reasons"] == ["data-plane-failed"]
        assert payload["dataplane"]["state"] == "failed"
        assert payload["loop_stale"] is False

    def test_a_healthy_data_plane_keeps_the_check_green(self):
        """The negative control for the test above: same wiring, ok verdict."""
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        monitoring.set_dataplane_verdict_source(
            lambda: {"state": "healthy", "detail": {"result_age_s": 1.0},
                     "error": None})
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_dataplane_verdict_source(None)
        assert status == 200, body
        payload = json.loads(body)
        assert payload["reasons"] == []
        assert payload["dataplane"]["state"] == "healthy"

    def test_an_unregistered_verdict_reader_is_unknown_never_a_failure(self):
        """A self-hosted lane with no reader is not a broken deployment.

        A check that is red for a wiring choice teaches operators to ignore it,
        so "not registered" must not fail — and must not silently read as
        ``healthy`` either (``registered: false`` says which it is).
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        monitoring.set_dataplane_verdict_source(None)
        status, body = _http_get(server.server_address[1])
        assert status == 200, body
        payload = json.loads(body)
        assert payload["dataplane"] == {"state": "unknown", "registered": False,
                                        "detail": None, "error": None}

    def test_a_raising_verdict_reader_fails_closed(self):
        """A verdict that cannot be read is not evidence of health (#4034)."""
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        monitoring.set_dataplane_verdict_source(
            lambda: (_ for _ in ()).throw(RuntimeError("reader died")))
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.set_dataplane_verdict_source(None)
        assert status == 503, body
        payload = json.loads(body)
        assert payload["dataplane"]["state"] == "failed"
        assert "reader died" in (payload["dataplane"]["error"] or "")

    def test_a_refused_control_poll_reds_the_listener(self):
        """A refused NO-I/O poll is its own verdict (#12477 review round 5).

        The window carries `control_refusing` and the listener must READ it —
        mutation-verified: flipping that arm to ignore it left the whole suite
        green, because the transport-level test only asserts the window value.
        Two polls (the threshold), not one: a single cold-start refusal is a real
        signal but not yet a process that cannot run its own handler.
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        try:
            for _ in range(monitoring.WAIT_BOUND_HEALTH_MIN_CONTROL_REFUSALS):
                monitoring.record_wait_bound_control_breach()
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.reset_wait_bound_breach_window()
        assert status == 503
        payload = json.loads(body)
        assert payload["reasons"] == ["control-refused"], payload
        assert payload["recent_breaches"]["control_refusing"] is True
        assert payload["recent_breaches"]["total"] == 0, (
            "a control refusal must not enter the data share's numerator")

    def test_one_refused_control_poll_does_not_red_the_listener(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        try:
            monitoring.record_wait_bound_control_breach()
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.reset_wait_bound_breach_window()
        assert status == 200, body

    def test_an_UNREADABLE_window_is_fail_closed_and_still_answers(self):
        """A channel the instrument cannot read is not evidence of health.

        Round 4's mutation check: flipping this arm to `refusing = False`
        (fail-open) left the whole suite green, so the recorded #3253/#4034
        decision had no gate. Two directions are asserted here — the verdict is
        RED, and the listener still ANSWERS (a raise inside `do_GET` is the
        dark-check class).
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        original = monitoring.wait_bound_breach_window
        try:
            monitoring.wait_bound_breach_window = lambda *_a, **_k: (
                monitoring._wait_bound_error("simulated unreadable", window=120.0))
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.wait_bound_breach_window = original
        assert status == 503, body
        payload = json.loads(body)
        assert "requests-refused" in payload["reasons"]
        assert payload["recent_breaches"]["error"] == "simulated unreadable"
        assert payload["recent_breaches"]["refusing"] is None

    def test_a_request_refused_inside_the_window_reports_503(self):
        """#12477: a REFUSED request is the door failing, not background noise.

        This is the signal that was live and unread on 2026-11-13:
        ``wait_bound_breaches.total`` reached 8 with a 504 on
        ``POST /v1/agent/signup`` while ``/health`` said ``ok`` and the platform
        said ``2/2``. The window (not the lifetime total) is what makes it a
        verdict: a breach from an hour ago is history, a breach from a moment
        ago is the product refusing a client.
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        for _ in range(10):
            monitoring.record_wait_bound_attempt("rest")
        for _ in range(10):
            monitoring.record_wait_bound_breach(
                monitoring.WAIT_BOUND_SURFACE_REST)
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.reset_wait_bound_breach_window()
        assert status == 503, body
        payload = json.loads(body)
        assert "requests-refused" in payload["reasons"]
        assert payload["recent_breaches"]["total"] >= 10
        assert payload["recent_breaches"]["share"] >= 0.5

    def test_one_designed_long_call_refusal_does_not_fail_the_check(self):
        """The opposite failure: a red on every legitimate slow call.

        The transport bound is breached BY DESIGN for slow-but-legitimate calls
        (~2.1% of them, p99 22 s against a 10 s bound), so `any breach -> 503`
        would fail every deploy. The threshold is what distinguishes the two.
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        # ONE long call among N healthy ones is the designed case: a single
        # breach in a minute of traffic is a share of ~2%, nowhere near the bar.
        for _ in range(50):
            monitoring.record_wait_bound_attempt(
                monitoring.WAIT_BOUND_SURFACE_MCP)
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_MCP)
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.reset_wait_bound_breach_window()
        assert status == 200, body
        assert json.loads(body)["recent_breaches"]["refusing"] is False

    def test_a_breach_outside_the_window_does_not_fail_the_check(self):
        """The window is a WINDOW: an old breach must not pin the check red.

        This is the ``#10185``/``#10620`` forever-red rule applied to the
        windowed read — the reason the cumulative counter was never folded into
        a verdict in the first place.
        """
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        monitoring.record_wait_bound_breach_recent(
            monitoring.WAIT_BOUND_SURFACE_REST,
            at=time.monotonic() - (monitoring.WAIT_BOUND_HEALTH_WINDOW_S + 60))
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.reset_wait_bound_breach_window()
        assert status == 200, body
        payload = json.loads(body)
        assert payload["recent_breaches"]["total"] == 0
        assert payload["recent_breaches"]["enabled"] is True
        assert payload["recent_breaches"]["refusing"] is None, (
            "no traffic inside the window is NOT DECIDED — an idle plane "
            "refuses nobody, so it must not read as a failure")

    def test_unknown_path_is_404(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        status, _ = _http_get(server.server_address[1], path="/metrics")
        assert status == 404

    def test_bind_never_does_a_dns_lookup(self, monkeypatch):
        """#2850 regression: the bind must not resolve the bind address.

        ``HTTPServer.server_bind`` calls ``socket.getfqdn('0.0.0.0')`` for the
        ``Server:`` header — a reverse-DNS round trip measured at **5.0 s** on
        a macOS box with no PTR record, executed on the event loop (the
        lifespan calls ``start_health_listener`` synchronously). Poisoning
        ``getfqdn`` is the deterministic form of "does the bind block on DNS":
        the listener must still come up, and still answer.
        """
        def _boom(*_a, **_k):
            raise AssertionError("socket.getfqdn on the startup path (#2850)")

        monkeypatch.setattr("socket.getfqdn", _boom)
        server = monitoring.start_health_listener(port=0, bind="0.0.0.0")
        assert server is not None
        monitoring.heartbeat_record()
        status, body = _http_get(server.server_address[1])
        assert status == 200, body

    def test_is_idempotent_per_port(self):
        a = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        b = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        assert a is b
        resolved = a.server_address[1]
        assert monitoring.start_health_listener(port=resolved, bind="127.0.0.1") is a

    def test_answers_while_a_sibling_event_loop_is_wedged(self):
        """The listener must not share fate with an asyncio loop (#2850 item 4:
        \"run off the asyncio event loop so it cannot be starved by the app's
        loop\"). A loop wedged inside a synchronous sleep in the same process
        must not delay the answer."""
        import asyncio
        import threading
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()

        def _wedge() -> None:
            async def _spin():
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    time.sleep(0.05)  # never awaits: wedges THIS loop
            asyncio.run(_spin())

        t = threading.Thread(target=_wedge, daemon=True)
        t.start()
        try:
            time.sleep(0.15)  # let the loop wedge
            start = time.monotonic()
            status, body = _http_get(server.server_address[1])
            elapsed = time.monotonic() - start
        finally:
            t.join(timeout=5)
        assert status == 200, body
        assert elapsed < 0.5, f"/healthz took {elapsed:.2f}s behind a wedged loop"

    def test_bind_failure_logs_and_returns_none_by_default(self, monkeypatch, caplog):
        """A busy port must not crash startup by default, but it must NOT be
        silent either — the platform check on that port will fail, loudly."""
        import logging
        import socket

        monkeypatch.delenv("TORTOISE_HEALTHZ_REQUIRED", raising=False)
        port = _free_port()
        squatter = socket.socket()
        squatter.bind(("0.0.0.0", port))
        squatter.listen(1)
        try:
            with caplog.at_level(logging.ERROR, logger="tortoise.monitoring"):
                server = monitoring.start_health_listener(port=port, bind="0.0.0.0")
        finally:
            squatter.close()
        assert server is None
        assert any("could not bind" in r.getMessage() for r in caplog.records)

    def test_bind_failure_is_fatal_when_required(self, monkeypatch):
        """``TORTOISE_HEALTHZ_REQUIRED=1`` turns the deploy-time contract into
        a hard failure instead of a logged degradation."""
        import socket

        monkeypatch.setenv("TORTOISE_HEALTHZ_REQUIRED", "1")
        port = _free_port()
        squatter = socket.socket()
        squatter.bind(("0.0.0.0", port))
        squatter.listen(1)
        try:
            with pytest.raises(RuntimeError, match="could not bind"):
                monitoring.start_health_listener(port=port, bind="0.0.0.0")
        finally:
            squatter.close()


class TestHealthzHardening:
    """#2850 review P1/P2: the unauthenticated liveness port must not become
    the way the machine is exhausted, and must not leak the interpreter."""

    @staticmethod
    def _raw(port: int, request: bytes, *, read_timeout: float = 5.0) -> bytes:
        import socket

        with socket.create_connection(("127.0.0.1", port), timeout=read_timeout) as s:
            s.settimeout(read_timeout)
            s.sendall(request)
            chunks = []
            while True:
                try:
                    data = s.recv(4096)
                except TimeoutError:
                    break
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)

    def test_version_banner_does_not_disclose_python(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        raw = self._raw(server.server_address[1],
                        b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert b"Server: tortoise-healthz" in raw, raw
        assert b"Python/" not in raw, "the liveness port leaks the Python version"
        assert raw.startswith(b"HTTP/1.1 200"), raw
        assert b"Connection: close" in raw

    def test_404_also_carries_the_fixed_banner(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        raw = self._raw(server.server_address[1],
                        b"GET /secrets HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert raw.startswith(b"HTTP/1.1 404"), raw
        assert b"Python/" not in raw

    def test_request_body_is_rejected_without_being_read(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        raw = self._raw(
            server.server_address[1],
            b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n"
            b"Connection: close\r\n\r\nhello")
        assert raw.startswith(b"HTTP/1.1 413"), raw

    def test_non_get_methods_are_405(self):
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        raw = self._raw(
            server.server_address[1],
            b"POST /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n"
            b"Connection: close\r\n\r\n")
        assert raw.startswith(b"HTTP/1.1 405"), raw

    def test_a_slow_connection_does_not_block_a_sibling_client(self):
        """Slowloris resistance: a half-open request holds a thread but a real
        check must still be answered promptly."""
        import socket
        import time

        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        port = server.server_address[1]
        slow = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            # Handshake started, request never terminated.
            slow.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")
            start = time.monotonic()
            status, body = _http_get(port)
            elapsed = time.monotonic() - start
        finally:
            slow.close()
        assert status == 200, body
        assert elapsed < 2.0, f"a sibling client waited {elapsed:.2f}s"

    def test_saturated_listener_sheds_load_with_503(self, monkeypatch):
        """The thread cap must answer 503 rather than spawn unbounded threads.

        Round-2 review: the pre-fix version set ``HEALTHZ_MAX_THREADS=0``, so
        EVERY connection took the reject branch and no slot was ever ACQUIRED
        — it could not observe a semaphore leak, the failure mode it appeared
        to guard. With cap=2 this asserts, in order:

        1. more than ``cap`` SEQUENTIAL requests all return 200 (proves slots
           are RELEASED, not leaked — a leak starts 503-ing after ``cap``);
        2. ``cap`` concurrently-held partial requests saturate the listener;
        3. every probe issued while saturated gets a DELIVERED 503 (round-2
           fix: unread request bytes used to make the close an RST, so the
           first probe saw 503 and later ones ``ConnectionResetError``);
        4. closing the held requests releases the slots and 200 comes back.
        """
        import socket
        import time

        monkeypatch.setattr(monitoring, "HEALTHZ_MAX_THREADS", 2)
        cap = monitoring.HEALTHZ_MAX_THREADS
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        port = server.server_address[1]
        monitoring.heartbeat_record()

        # (1) cap*2+1 SEQUENTIAL checks must ALL be 200. Any leaked slot would
        # turn these into 503s well before the loop ends.
        for i in range(2 * cap + 1):
            status, body = _http_get(port)
            assert status == 200, (i, status, body)

        # (2) Pin every slot with a partial request: the handler thread blocks
        # reading the request line, so it never releases while held.
        held = []
        try:
            for _ in range(cap):
                s = socket.create_connection(("127.0.0.1", port), timeout=5)
                s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")
                held.append(s)

            # (3) Saturated: each probe must get a DELIVERED 503. Poll until
            # the accept loop has handed both held sockets to threads (they
            # hold for the 5s total deadline, so there is ample window), then
            # require a run of clean 503s.
            deadline = time.monotonic() + 3.0
            status, body = None, b""
            while time.monotonic() < deadline:
                status, body = _http_get(port)
                if status == 503:
                    break
                time.sleep(0.02)
            assert status == 503, (status, body)
            for i in range(3):
                status, body = _http_get(port)
                assert status == 503, (
                    f"probe {i} after the first shed got {status} not 503 "
                    f"(an RST would have raised before reaching this assert): "
                    f"{body!r}")
                assert b"overloaded" in body, body
        finally:
            for s in held:
                s.close()

        # (4) Slots return: the listener recovers.
        deadline = time.monotonic() + 5.0
        status, body = None, b""
        while time.monotonic() < deadline:
            status, body = _http_get(port)
            if status == 200:
                break
            time.sleep(0.05)
        assert status == 200, body

    @staticmethod
    def _socketpair():
        import socket

        left, right = socket.socketpair()
        left.settimeout(5)
        return left, right

    def test_reject_path_drains_the_unread_request_before_closing(self):
        """Round-2 review (a): the 503 is written and then the socket is
        closed while the request bytes are STILL QUEUED — the kernel answers
        that close with RST instead of FIN, an RST discards the client's
        receive buffer, and the 503 is LOST (the deploy lane saw "first probe
        503, every later probe ConnectionResetError").

        macOS did not reproduce the RST in this suite, so this asserts the
        MECHANISM deterministically with a socketpair: the request is in the
        rejected socket's receive queue, and after the reject the queue must be
        EMPTY (``MSG_DONTWAIT`` → ``BlockingIOError``), while the peer still
        reads an intact 503. Without the drain the queued request is still
        there and this fails.
        """
        left, right = self._socketpair()
        try:
            left.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                         b"Connection: close\r\n\r\n")
            monitoring._HealthzServer._reject_overloaded(right)

            left.settimeout(2)
            head = left.recv(4096)
            assert head.startswith(b"HTTP/1.1 503"), head
            assert b"overloaded" in head, head

            right.settimeout(0)  # non-blocking probe of the receive queue
            with pytest.raises(BlockingIOError):
                right.recv(1)
        finally:
            left.close()
            right.close()

    def test_reject_overloaded_returns_without_waiting_for_the_client(self):
        """Round-3 review P1: the accept path must not WAIT on the rejected
        client. The old blocking ``_drain_unread(..., 0.2, ...)`` spent its full
        deadline once the queued request had been consumed (the peer stays
        open), costing ~0.2s of accept time per rejected connection — ~5
        conn/s, which lets an unauthenticated flood keep the 5-deep backlog
        full and starve the one endpoint that must never go dark.
        """
        import time

        left, right = self._socketpair()
        try:
            left.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n"
                         b"Connection: close\r\n\r\n")
            start = time.monotonic()
            monitoring._HealthzServer._reject_overloaded(right)
            elapsed = time.monotonic() - start
            # The 503 still reaches the client...
            left.settimeout(2)
            head = left.recv(4096)
            assert head.startswith(b"HTTP/1.1 503"), head
        finally:
            left.close()
            right.close()
        assert elapsed < 0.12, (
            f"reject cost {elapsed:.3f}s of accept time — the drain still waits")

    def test_nonblocking_drain_is_immediate_and_restores_blocking_mode(self):
        import time

        left, right = self._socketpair()
        try:
            left.sendall(b"x" * 4096)
            start = time.monotonic()
            monitoring._drain_unread_now(right, 8192)
            elapsed = time.monotonic() - start
            assert right.gettimeout() is None, "blocking mode was not restored"
            right.settimeout(0)
            with pytest.raises(BlockingIOError):
                right.recv(1)
        finally:
            left.close()
            right.close()
        assert elapsed < 0.12, f"non-blocking drain took {elapsed:.3f}s"

    def test_drain_unread_is_bounded_in_bytes_and_time(self):
        """Round-2 review: the drain must not itself become the slowloris it
        exists to prevent — bounded on BOTH axes (byte cap, total deadline)."""
        import time

        # Byte cap: 4096 queued, cap 1024 → at most 1024 consumed.
        left, right = self._socketpair()
        try:
            left.sendall(b"x" * 4096)
            monitoring._drain_unread(right, 1.0, 1024)
            right.settimeout(0)
            remaining = right.recv(65536)
            assert len(remaining) >= 4096 - 1024, (
                f"drain consumed more than the cap: {len(remaining)} left")
        finally:
            left.close()
            right.close()

        # Time bound: nothing queued and the peer stays open → the drain must
        # return at its own deadline, not block for the handler timeout.
        left, right = self._socketpair()
        try:
            start = time.monotonic()
            monitoring._drain_unread(right, 0.15, 8192)
            elapsed = time.monotonic() - start
        finally:
            left.close()
            right.close()
        assert 0.05 < elapsed < 1.0, f"drain took {elapsed:.2f}s"

    def test_a_trickling_client_is_cut_off_by_the_total_deadline(self, monkeypatch):
        """Round-2 review (b): ``timeout`` is PER-RECV, so a client sending one
        byte every few seconds never trips it and holds a handler thread
        FOREVER. With ``HEALTHZ_MAX_THREADS=8`` a trickle can pin every slot and
        make the liveness signal permanently dark — the worst outcome for the
        endpoint that must never go dark. The total deadline must close it."""
        import socket
        import time

        monkeypatch.setattr(monitoring._HealthzHandler, "total_timeout", 0.3)
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        monitoring.heartbeat_record()
        port = server.server_address[1]
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        start = time.monotonic()
        closed = False
        try:
            while time.monotonic() - start < 4.0:
                try:
                    s.sendall(b"G")  # one byte, never a complete request line
                except OSError:
                    closed = True
                    break
                time.sleep(0.05)
                try:
                    s.settimeout(0.05)
                    if s.recv(1) == b"":
                        closed = True
                        break
                except TimeoutError:
                    continue
                except OSError:
                    closed = True
                    break
        finally:
            s.close()
        elapsed = time.monotonic() - start
        assert closed, "the total deadline never closed a trickling connection"
        assert elapsed < 2.5, f"trickle held the handler for {elapsed:.2f}s"

    def test_default_port_env_typos_fall_back_instead_of_crashing_boot(self, monkeypatch):
        """#2850 review P2: `http`/`-1`/`70000` used to raise ValueError and
        OverflowError out of the UNGUARDED _start_liveness call and abort
        lifespan.startup() — a typo crash-looped the machine at boot."""
        for raw in ("http", "-1", "70000", "9090.5"):
            monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", raw)
            assert monitoring.resolve_healthz_target() == (
                monitoring.HEALTHZ_BIND, monitoring.HEALTHZ_PORT), raw
        # Valid values (including the ephemeral 0 tests rely on) are honoured.
        monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", "0")
        assert monitoring.resolve_healthz_target()[1] == 0
        monkeypatch.setenv("TORTOISE_HEALTHZ_PORT", "8123")
        assert monitoring.resolve_healthz_target()[1] == 8123
        # An explicit out-of-range argument is also clamped, not raised.
        assert monitoring.resolve_healthz_target(port=99999)[1] == monitoring.HEALTHZ_PORT

    def test_non_oserror_bind_failure_is_still_contained(self, monkeypatch):
        """The widened except: OverflowError/ValueError from a bind must be
        logged and contained exactly like an OSError."""

        class _Boom(monitoring._HealthzServer):
            def __init__(self, *a, **k):
                raise OverflowError("port out of range")

        monkeypatch.setattr(monitoring, "_HealthzServer", _Boom)
        monkeypatch.delenv("TORTOISE_HEALTHZ_REQUIRED", raising=False)
        assert monitoring.start_health_listener(port=0, bind="127.0.0.1") is None

    def test_required_accepts_truthy_spellings(self, monkeypatch):
        """`required=true` must not silently do nothing (review P2)."""
        import socket

        for raw in ("1", "true", "TRUE", "yes", "on"):
            monkeypatch.setenv("TORTOISE_HEALTHZ_REQUIRED", raw)
            port = _free_port()
            squatter = socket.socket()
            squatter.bind(("0.0.0.0", port))
            squatter.listen(1)
            try:
                with pytest.raises(RuntimeError, match="could not bind"):
                    monitoring.start_health_listener(port=port, bind="0.0.0.0")
            finally:
                squatter.close()


class TestStallWatchdog:
    """#2850 item 5: exit a genuinely hung process so the platform restarts it."""

    @pytest.fixture(autouse=True)
    def _isolated_ticker(self):
        """No recorded ticker leaks IN or OUT of a test.

        ``note_heartbeat_task`` records a process-global task; a hosted-API
        test leaving a cancelled one behind would disarm the ceiling in a later
        test (a cancelled ticker correctly means "cannot tick"), and a fake
        left behind would arm it. Both directions are flakiness, so reset on the
        way in AND out.
        """
        monitoring._reset_heartbeat_task()
        try:
            yield
        finally:
            monitoring._reset_heartbeat_task()

    def test_default_threshold_is_conservative_and_env_overridable(
            self, monkeypatch, caplog):
        """#2850 review P0/P2: the self-kill is OFF by default and the enabled
        floor is cross-validated against LOOP_STALE_AFTER."""
        import logging

        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        assert monitoring.LOOP_STALL_EXIT_S == 0.0
        assert monitoring._loop_stall_threshold() == 0.0

        # An enabled but absurdly small value is clamped UP: a sub-second
        # threshold turns a GC pause into a permanent crash loop, and a value
        # at/below LOOP_STALE_AFTER would kill the process before /healthz
        # could ever report. It must strictly exceed the report window.
        floor = max(monitoring.LOOP_STALL_EXIT_FLOOR_S,
                    monitoring.LOOP_STALE_AFTER * 2.0)
        assert floor > monitoring.LOOP_STALE_AFTER
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "0.5")
        assert monitoring._loop_stall_threshold() == floor
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "1")
        assert monitoring._loop_stall_threshold() == floor

        # A genuinely conservative value is honoured unchanged.
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "600")
        assert monitoring._loop_stall_threshold() == 600.0

        # 0 is the documented disable; negative is a typo — disable it too, but
        # LOUDLY (the pre-review code logged only at INFO and silently turned a
        # `-30` typo into "no guard" with no signal).
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "0")
        assert monitoring._loop_stall_threshold() == 0
        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "-30")
        with caplog.at_level(logging.WARNING, logger="tortoise.monitoring"):
            assert monitoring._loop_stall_threshold() == 0
        assert any(r.levelno >= logging.WARNING for r in caplog.records)

        monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", "banana")
        assert monitoring._loop_stall_threshold() == 0

    def test_non_finite_threshold_disables_instead_of_arming(self, monkeypatch,
                                                             caplog):
        """Round-2 review P2: ``float()`` ACCEPTS nan/inf and neither is
        caught by the 0/negative guards (``nan == 0`` and ``nan < 0`` are both
        False). A nan threshold armed the killer while ``age <= nan`` stayed
        False forever, so a healthy ticking loop read as permanently stale and
        the process restart-looped every ~6s from boot — the round-1 P0 back
        through the validation door. Both forms must DISABLE, loudly, and must
        start no killer thread.
        """
        import logging

        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)
        for raw in ("nan", "NaN", "inf", "Infinity", "-inf"):
            caplog.clear()
            monkeypatch.setenv("TORTOISE_LOOP_STALL_EXIT_S", raw)
            with caplog.at_level(logging.ERROR, logger="tortoise.monitoring"):
                threshold = monitoring._loop_stall_threshold()
            assert threshold == 0.0, (raw, threshold)
            assert any(r.levelno >= logging.ERROR for r in caplog.records), raw
            assert monitoring.start_stall_watchdog(
                exit_fn=lambda *_: None) is None, (
                f"{raw!r} armed a killer thread")

    def test_unset_or_zero_threshold_starts_no_killer_thread(self, monkeypatch):
        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)
        assert monitoring.start_stall_watchdog(exit_fn=lambda *_: None) is None
        assert monitoring.start_stall_watchdog(
            threshold_s=0, exit_fn=lambda *_: None) is None
        assert monitoring.start_stall_watchdog(
            threshold_s=-5, exit_fn=lambda *_: None) is None
        # Round-3 review P2: the PROGRAMMATIC API must reject a non-finite
        # threshold too. ``nan <= 0`` is False, so without the isfinite guard
        # this armed a killer whose ``age <= nan`` comparison is False forever.
        assert monitoring.start_stall_watchdog(
            threshold_s=float("nan"), exit_fn=lambda *_: None) is None
        assert monitoring.start_stall_watchdog(
            threshold_s=float("inf"), exit_fn=lambda *_: None) is None

    @staticmethod
    def _arm(fired, stop, *, threshold=0.2, **kwargs):
        """Arm a watchdog whose loop has demonstrably ticked twice and whose
        workload is idle (the two non-age preconditions, #2850 review P2)."""
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring.heartbeat_record()  # synthetic startup tick
        monitoring.heartbeat_record()  # a real loop_heartbeat_task tick
        kwargs.setdefault("poll_interval", 0.05)
        return monitoring.start_stall_watchdog(
            threshold, exit_fn=fired.append, stop_event=stop, **kwargs)

    def test_fires_when_the_loop_is_stale(self):
        import threading
        import time

        fired: list = []
        stop = threading.Event()
        thread = self._arm(fired, stop, consecutive_windows=1)
        assert thread is not None
        try:
            deadline = time.monotonic() + 5.0
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            stop.set()
            thread.join(timeout=2)
        assert fired == [1], "watchdog did not fire on a stale idle loop"

    def test_hard_ceiling_fires_even_with_a_request_in_flight(self,
                                                             monkeypatch):
        """The 2026-11-02 outage, as a regression test.

        The idle gate is TRUE by construction during the wedge it guards: an
        open SSE stream on ``GET /mcp`` holds ``workload_in_flight`` above zero
        for the connection's whole life, so the soft path vetoed the kill
        forever and the machine hung for 97 minutes reporting 2/2 checks
        passing. The hard ceiling must fire WITHOUT the idle gate.
        """
        import threading
        import time

        # Exercise the REAL env parser, not a monkeypatched constant: a broken
        # parser is otherwise invisible (#2850 review P2).
        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.15")
        assert monitoring._loop_stall_hard_exit_s() == 0.15
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring.workload_enter()  # a stream is open — NOT idle, forever
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()
            assert monitoring.workload_is_idle() is False
            thread = monitoring.start_stall_watchdog(
                None, exit_fn=fired.append, stop_event=stop, poll_interval=0.05)
            assert thread is not None, (
                "a hard ceiling must arm the watchdog even when the soft "
                "idle-gated threshold is disabled")
            deadline = time.monotonic() + 5.0
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            # Cleanup runs even if an assert above fires, so the gauge cannot
            # leak into a sibling test (#2850 review P2) — and it runs AFTER
            # the thread is stopped, so the reset cannot authorise a late kill.
            self._disarm(thread, stop)
        assert fired == [1], (
            "the in-flight gauge vetoed the hard ceiling — this is the "
            "permanent-silent-outage bug (#2850)")

    def test_the_hard_ceiling_does_not_fire_without_one(self, monkeypatch):
        """The safety property survives: a busy loop is still never killed
        unless an operator arms a ceiling."""
        import threading
        import time

        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)
        assert monitoring._loop_stall_hard_exit_s() == 0.0
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()
            monitoring.workload_enter()
            thread = monitoring.start_stall_watchdog(
                0.1, exit_fn=fired.append, stop_event=stop,
                poll_interval=0.05, consecutive_windows=1)
            assert thread is not None
            time.sleep(0.5)
        finally:
            self._disarm(thread, stop)
        assert fired == [], "a busy loop must not be killed without a ceiling"

    @staticmethod
    def _disarm(thread, stop):
        """STOP the watcher, and only THEN reset any global it reads.

        The reverse order is a real flake, not a style nit (measured in this
        lane: `test_the_hard_ceiling_does_not_fire_without_one` failed once in
        ~15 runs on a loaded box). Resetting the workload gauge or the recorded
        ticker while the thread is still polling lets it observe a *clean*
        state beside a stale heartbeat — and it fires its ``exit_fn``, which is
        exactly what these tests assert did NOT happen.
        """
        stop.set()
        if thread is not None:
            thread.join(timeout=2)
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()

    @staticmethod
    def _fake_ticker(*, done=False, cancelled=False, exc=None,
                     unreadable=False):
        """A stand-in for the heartbeat ticker task — only the three methods
        ``heartbeat_task_is_dead`` reads, plus the callback registration that
        ``note_heartbeat_task`` performs.

        ``unreadable`` models the fail-open hazard the review named: a task
        whose state cannot be read at all.
        """
        class _FakeTicker:
            def __init__(self):
                self.callbacks: list = []

            def cancelled(self):
                return cancelled

            def done(self):
                if unreadable:
                    raise RuntimeError("ticker state unavailable")
                return done

            def exception(self):
                return exc

            def add_done_callback(self, cb):
                self.callbacks.append(cb)

        return _FakeTicker()

    def test_heartbeat_ticker_verdict_is_derived_from_the_task(self):
        """R3 review P2: the verdict must FOLLOW the recorded ticker.

        The old ``_HEARTBEAT_TASK_DEAD`` was a one-way latch, so one ticker
        death disarmed the ceiling for the whole process even after
        ``_start_liveness`` installed a fresh ticker
        (``hosted_api.py::_start_liveness``).
        Every end state of the CURRENT task must disarm, and a re-armed running
        ticker must re-arm the ceiling.
        """
        try:
            monitoring._reset_heartbeat_task()
            assert monitoring.heartbeat_task_is_dead() is False, (
                "nothing instrumented: the ceiling fires on age alone")

            running = self._fake_ticker()
            monitoring.note_heartbeat_task(running)
            assert monitoring.heartbeat_task_is_dead() is False

            for label, ticker in (
                    ("raised", self._fake_ticker(
                        done=True, exc=RuntimeError("boom"))),
                    ("returned cleanly", self._fake_ticker(done=True)),
                    ("cancelled", self._fake_ticker(
                        done=True, cancelled=True)),
                    ("unreadable", self._fake_ticker(unreadable=True))):
                monitoring.note_heartbeat_task(ticker)
                assert monitoring.heartbeat_task_is_dead() is True, (
                    f"a ticker that {label} cannot produce another tick, so "
                    "the ceiling must not act on its stale heartbeat")

            # The sticky-flag regression, stated as an assertion: a ticker
            # death must not disarm a SUBSEQUENTLY re-armed ticker.
            monitoring.note_heartbeat_task(self._fake_ticker())
            assert monitoring.heartbeat_task_is_dead() is False, (
                "the verdict must not outlive the ticker that produced it — "
                "a latched flag silently disarms the ceiling for the rest of "
                "the process")
        finally:
            monitoring._reset_heartbeat_task()

    def test_note_heartbeat_task_reports_death_but_not_cancellation(
            self, caplog):
        """Review P2: the guard's SET PATH was untested (``note_heartbeat_task``
        appeared in no test) and failed open — a suppressed read or a suppressed
        ``add_done_callback`` made the whole guard a no-op. Drive a fake task
        through it in both the death and the cancel case."""
        import logging

        try:
            dead = self._fake_ticker(done=True, exc=RuntimeError("ticker died"))
            with caplog.at_level(logging.CRITICAL):
                monitoring.note_heartbeat_task(dead)
                assert len(dead.callbacks) == 1, (
                    "the death callback was never registered — the operator "
                    "signal and the verdict both depend on it")
                dead.callbacks[0](dead)          # the real callback path
            assert monitoring.heartbeat_task_is_dead() is True
            assert any(
                "heartbeat TASK died" in r.getMessage()
                for r in caplog.records if r.levelno == logging.CRITICAL), (
                "a ticker death must be reported at CRITICAL")

            caplog.clear()
            cancelled = self._fake_ticker(done=True, cancelled=True)
            with caplog.at_level(logging.CRITICAL):
                monitoring.note_heartbeat_task(cancelled)
                cancelled.callbacks[0](cancelled)
            assert not any(
                "heartbeat TASK died" in r.getMessage()
                for r in caplog.records), (
                "an orderly shutdown cancels the ticker; it is not a fault")
            assert monitoring.heartbeat_task_is_dead() is True, (
                "…but a cancelled ticker still cannot tick, so the ceiling "
                "must stay disarmed (fail-closed)")
        finally:
            monitoring._reset_heartbeat_task()

    def test_hard_ceiling_refuses_to_fire_when_the_ticker_itself_died(
            self, monkeypatch, caplog):
        """The crash-loop this MUST not add (review P2): if the heartbeat TASK
        dies while the loop is healthy, the heartbeat is stale forever and the
        ceiling would ``os._exit`` a HEALTHY process every threshold until the
        platform's ``max_retries`` are spent and the machine is left STOPPED
        (Fly: ``on-fail``, ``max_retries 10``). A dead ticker is an operator
        signal, never permission to kill.

        Driven through a REAL asyncio task — the old test monkeypatched the
        flag, so a broken derivation was invisible.
        """
        import asyncio
        import logging
        import threading
        import time

        async def _boom():
            raise RuntimeError("ticker died")

        async def _spawn():
            task = asyncio.ensure_future(_boom())
            monitoring.note_heartbeat_task(task)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return task

        ticker = asyncio.run(_spawn())
        assert ticker.done() and not ticker.cancelled()
        assert monitoring.heartbeat_task_is_dead() is True

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.1")
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()
            thread = monitoring.start_stall_watchdog(
                None, exit_fn=fired.append, stop_event=stop, poll_interval=0.05)
            assert thread is not None
            time.sleep(0.6)
        finally:
            self._disarm(thread, stop)
        assert fired == [], (
            "a dead heartbeat ticker must NOT be treated as a wedge — this "
            "would restart-loop a healthy process")
        assert sum(
            1 for r in caplog.records
            if r.levelno == logging.CRITICAL
            and "not provably a wedge" in r.getMessage()) == 1, (
            "the refusal must be reported exactly ONCE per process, not once "
            "per poll (~43k lines/day at the hosted interval)")

    def test_hard_ceiling_fires_before_the_min_ticks_liveness_gate(
            self, monkeypatch):
        """Review P2: the hard branch sat BEHIND ``if ticks < min_ticks``.

        ``min_ticks`` exists so a slow BOOT is not mistaken for a wedge, which
        is about the first seconds. A loop that wedges during startup — only the
        synthetic tick at ``hosted_api.py::_start_liveness``
        (``heartbeat_record()``), never the real ticker's second
        tick — never advances ``ticks``, so it hung indefinitely with the
        ceiling armed. Past the ceiling the boot rationale no longer applies.
        """
        import threading
        import time

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.15")
        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()
        thread = None
        try:
            monitoring.heartbeat_record()   # the synthetic startup tick ONLY
            assert monitoring.heartbeat_read()[1] == 1
            thread = monitoring.start_stall_watchdog(
                None, exit_fn=fired.append, stop_event=stop, poll_interval=0.05)
            assert thread is not None
            deadline = time.monotonic() + 3.0
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            self._disarm(thread, stop)
        assert fired == [1], (
            "a loop that wedges before its SECOND tick never grows ``ticks`` "
            "— the min_ticks gate must not be able to hold the ceiling off")

    def test_hard_ceiling_binds_below_a_larger_soft_threshold(
            self, monkeypatch):
        """Review P2: this ordering had no discriminating test — every other
        test either disables the soft threshold or passes ``threshold=None``,
        so a regression to ``max(threshold_s, hard_exit_s)`` passed unchanged.

        With soft 5s and ceiling 0.15s, a real CEILING fires at ~0.15s; the
        ``max()`` mutant would wait 5s.
        """
        import threading
        import time

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.15")
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()
            assert monitoring.workload_is_idle() is True
            thread = monitoring.start_stall_watchdog(
                5.0, exit_fn=fired.append, stop_event=stop,
                poll_interval=0.05)
            assert thread is not None
            deadline = time.monotonic() + 1.5
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            self._disarm(thread, stop)
        assert fired == [1], (
            "the ceiling was degraded to max(threshold, ceiling): an operator "
            "who arms soft 5s beside a 0.15s ceiling must still exit at 0.15s")

    def test_hard_ceiling_does_not_fire_on_a_healthy_loop(self, monkeypatch):
        """The ceiling's NEGATIVE (#10585 review P2): an ARMED ceiling must
        leave a still-ticking loop completely alone.

        Every other test that arms the ceiling drives ``age`` PAST it (or never
        enters the branch), so the whole six-test set passes an INVERTED
        comparison — ``age < hard_exit_s``, i.e. exit while the loop is
        HEALTHY. ``<`` and ``>=`` are each other's default mutation operator
        (PIT's ``NEGATE_CONDITIONALS``, active by default), and only a test
        that asserts the FALSE branch kills that mutant.

        Why it matters in the deployed shape rather than in the abstract:
        ``fly.toml`` arms 600s with ``poll_interval = min(2.0, ceiling/4)``
        (``monitoring.py``), so an inverted comparison ``os._exit(1)``s a
        healthy machine within ~2s of EVERY boot, up to ``retries = 10``, and
        leaves it STOPPED — the "silent hang replaced by a silent stop" this
        PR's own ``fly.toml`` comment names as the worst direction, and the one
        the dead-ticker disarm exists to prevent. ``conftest.py`` pins the
        ceiling to 0 for the session, so the soft path's negative
        (``test_does_not_fire_on_a_healthy_loop``) cannot cover it.
        """
        import threading
        import time

        # The REAL env parser, not a monkeypatched constant (same reason as
        # ``test_hard_ceiling_fires_even_with_a_request_in_flight``).
        #
        # 0.5s, not 0.15s (#10585 review, UNVERIFIED note): this is the ONE
        # armed-ceiling test that needs the heartbeat to stay fresh across
        # EVERY poll, so a scheduling gap longer than the ceiling fails it
        # where every other armed test would only be helped by a delay. At
        # 0.15s a 150 ms stall on a loaded runner is enough; at 0.5s with the
        # ticker refreshing every 20 ms the tolerance is ~25x the tick period.
        # The mutant discrimination is unchanged — an INVERTED comparison
        # (``age < hard_exit_s``) fires at age ~= 0.02s, which is below BOTH
        # ceilings, so ``fired == []`` still kills it.
        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.5")
        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        assert monitoring._loop_stall_hard_exit_s() == 0.5
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()

        def _ticker() -> None:
            while not stop.is_set():
                monitoring.heartbeat_record()
                time.sleep(0.02)

        ticker = threading.Thread(
            target=_ticker, name="test-hb-ticker", daemon=True)
        thread = None
        ticker.start()
        try:
            thread = monitoring.start_stall_watchdog(
                None, exit_fn=fired.append, stop_event=stop,
                poll_interval=0.05)
            assert thread is not None, "the armed ceiling must start the thread"
            time.sleep(1.6)   # ~3x the ceiling, heartbeat kept fresh throughout
        finally:
            self._disarm(thread, stop)
            ticker.join(timeout=2)
        assert fired == [], (
            "the armed HARD ceiling exited a HEALTHY, still-ticking loop — in "
            "the deployed shape (600s ceiling, <=2s poll) that is a kill "
            "within ~2s of every boot until the retries are spent and the "
            "machine is left STOPPED")

    def test_hard_ceiling_never_ticked_neither_fires_nor_kills_the_thread(
            self, monkeypatch):
        """#10585 review P2: dropping the ``age is not None`` guard is
        unpinned, and it does NOT fail safe.

        Every armed-ceiling test starts at ``ticks >= 1``, so the ``ticks ==
        0`` case never executes: there ``age`` is ``None`` and ``None >=
        hard_exit_s`` raises ``TypeError`` INSIDE the watchdog thread, which
        silently kills the thread — losing the ceiling entirely, while the
        process still looks armed (the thread object is alive for a moment and
        then just dies). A never-ticked loop is not evidence of anything, so the
        correct behaviour is to record nothing and keep polling.
        """
        import threading
        import time

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.02")
        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()
        thread = None
        try:
            assert monitoring.heartbeat_read()[1] == 0
            assert monitoring.loop_heartbeat_age() is None
            thread = monitoring.start_stall_watchdog(
                None, exit_fn=fired.append, stop_event=stop,
                poll_interval=0.01)
            assert thread is not None
            time.sleep(0.3)   # ~30 polls, all with ``ticks == 0``
            assert thread.is_alive(), (
                "the watchdog thread DIED on a never-ticked loop — an "
                "exception inside it loses the ceiling silently, and the "
                "deployment still believes the ceiling is armed")
        finally:
            self._disarm(thread, stop)
        assert fired == [], (
            "a loop with no timestamp at all is not evidence of a wedge; "
            "there is nothing to measure")

    def test_dead_ticker_branch_logs_once_not_once_per_poll(
            self, monkeypatch, caplog):
        """R3 review P2: the dead-ticker branch ``continue``d with no latch —
        one CRITICAL per poll, ~43k lines/day at the hosted interval."""
        import logging
        import threading
        import time

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "0.05")
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()
        monitoring.note_heartbeat_task(
            self._fake_ticker(done=True, exc=RuntimeError("boom")))
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()
            with caplog.at_level(logging.CRITICAL):
                thread = monitoring.start_stall_watchdog(
                    None, exit_fn=fired.append, stop_event=stop,
                    poll_interval=0.01)
                assert thread is not None
                time.sleep(0.3)
        finally:
            self._disarm(thread, stop)
        assert fired == []
        refusals = [r for r in caplog.records
                    if "not provably a wedge" in r.getMessage()]
        assert len(refusals) == 1, (
            f"the refusal was logged {len(refusals)} times across ~30 polls — "
            "it must be latched to once per process")

    def test_the_soft_path_also_refuses_a_dead_ticker(self, monkeypatch,
                                                      caplog):
        """#10585 review P2: the ticker verdict had ONE call site — inside the
        HARD branch. With soft armed BELOW the ceiling (the reachable ordering:
        an operator sets ``TORTOISE_LOOP_STALL_EXIT_S=300`` beside the shipped
        600s ceiling), a dead ticker freezes the heartbeat forever; at
        ``age >= 300`` the hard branch is not true yet, so control reached the
        soft path, which never looked at the ticker and exited a HEALTHY
        process after ``consecutive_windows`` — repeatedly, up to the
        platform's ``max_retries``: the exact restart-loop the hard-branch
        guard was added to prevent.

        Pre-fix this test fires: nothing in the soft path consulted the task.
        """
        import logging
        import threading
        import time

        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)
        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring._reset_heartbeat_task()
        monitoring.note_heartbeat_task(
            self._fake_ticker(done=True, exc=RuntimeError("boom")))
        thread = None
        try:
            monitoring.heartbeat_record()
            monitoring.heartbeat_record()   # ticks >= LOOP_STALL_EXIT_MIN_TICKS
            with caplog.at_level(logging.CRITICAL):
                thread = monitoring.start_stall_watchdog(
                    0.15, exit_fn=fired.append, stop_event=stop,
                    poll_interval=0.02, consecutive_windows=1)
                assert thread is not None, (
                    "a programmatic soft threshold must still arm the watchdog")
                time.sleep(0.4)
        finally:
            self._disarm(thread, stop)
        assert fired == [], (
            "the SOFT path exited on a heartbeat frozen by a DEAD TICKER, not "
            "by a wedged loop — a healthy process would restart-loop up to the "
            "platform's max_retries")
        refusals = [r for r in caplog.records
                    if "not provably a wedge" in r.getMessage()]
        assert len(refusals) == 1, (
            f"the soft-path refusal was logged {len(refusals)} times across "
            "~20 polls — it shares the hard branch's once-per-process latch")

    def test_the_env_contract_declares_the_hard_ceiling(self):
        """#10585 review P2: the knob the HOSTED deployment arms in fly.toml
        was absent from ``.env.example`` — the repo's declared env contract —
        while its sibling got a full paragraph. An operator looking for the
        name found nothing, and the paragraph that WAS there stated the loop
        exit "also requires … no request in flight", which is false for the
        mechanism the hosted app runs and is the exact belief the 97-minute
        outage sat behind.
        """
        from pathlib import Path

        contract = (Path(__file__).resolve().parent.parent
                    / ".env.example").read_text(encoding="utf-8")
        lines = contract.splitlines()
        decl = [i for i, line in enumerate(lines)
                if "TORTOISE_LOOP_STALL_HARD_EXIT_S" in line]
        assert decl, (
            "the hard ceiling must be declared where an operator looks for the "
            "name to set — .env.example — not only in fly.toml")
        block = "\n".join(lines[max(0, decl[0] - 20):decl[0]])
        assert "in-flight" in block, (
            "its paragraph must say what makes it different from the soft "
            "path: it IGNORES the in-flight gauge")

    def test_the_deployment_declares_the_restart_the_ceiling_needs(self):
        """#10585 review P2: the ceiling's PRECONDITION was unversioned.

        ``TORTOISE_LOOP_STALL_HARD_EXIT_S`` only turns a wedged loop into a
        self-heal because the machine is restarted after a NON-ZERO EXIT. That
        policy used to be a MACHINE attribute read once by hand
        (``fly machine status … --display-config``) and asserted nowhere, while
        ``fly.toml`` claimed it could not be a file key — which Fly's own docs
        refute (``[[restart]]`` / ``policy`` / ``retries`` / ``processes``).
        A recreate was therefore free to drop it silently, and the failure
        direction is the worst one: the ceiling fires, the exit lands, and the
        machine goes STOPPED — the silent hang replaced by a silent stop.

        So the policy is declared in ``fly.toml`` and pinned here: deleting the
        block (or disarming the restart) turns this test red instead of
        silently disarming the self-heal in production.
        """
        import tomllib
        from pathlib import Path

        cfg = tomllib.loads(
            (Path(__file__).resolve().parent.parent / "fly.toml")
            .read_text(encoding="utf-8"))

        blocks = cfg.get("restart") or []
        assert blocks, (
            "fly.toml declares no [[restart]] block, so the hard ceiling's "
            "exit is not versionably a RESTART — a machine recreated without "
            "the machine-level policy turns it into a STOPPED machine")
        covering = [b for b in blocks
                    # a block with no `processes` applies to every machine
                    if "app" in b.get("processes", ["app"])]
        assert covering, (
            f"no [[restart]] block covers the `app` process group: {blocks}")
        for b in covering:
            assert b.get("policy") == "on-failure", (
                "only `on-failure` restarts a NON-ZERO exit (the ceiling's "
                f"`os._exit(1)`); got policy={b.get('policy')!r}")
            assert int(b.get("retries", 0)) >= 1, (
                "a restart policy with zero retries never restarts: "
                f"{b}")

    def test_the_armed_knob_is_declared_fly_toml_env_so_a_gate_can_see_it(self):
        """#10585 review P2: nothing could see whether PRODUCTION carried the knob.

        ``fly.toml`` ``[env]`` arms ``TORTOISE_LOOP_STALL_HARD_EXIT_S = "600"``,
        but the name was not declared in
        ``.github/scripts/fly-managed-secrets.txt``, and
        ``check-fly-machine-env.py`` — the post-deploy gate — iterates ONLY the
        names that manifest declares ``fly-toml-env``. So "production was
        deployed and the RUNNING MACHINE does not carry the ceiling" was GREEN
        everywhere, and the only signal was ``_loop_stall_hard_exit_s()``
        returning ``0.0`` inside the process.

        That is the #4568 class (measured there: a product flag off for ~5 h
        with every gate green), and here the thing silently lost is the wedge
        ceiling itself, which is this PR's whole subject. A stale machine, or a
        recreate that drops the ``[env]`` value, disarms the self-heal with no
        gate, no warning and no red.

        The manifest's own three ``fly-toml-env`` conditions are checked against
        the gate's inputs rather than restated: the name must be an ASSIGNED key
        in ``fly.toml [env]``, and the deploy must not stamp it (a stamped value
        becomes a Fly secret that shadows the versioned one).
        """
        import tomllib
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent

        declared = {}
        for line in (root / ".github" / "scripts" / "fly-managed-secrets.txt"
                     ).read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            name, _, source = line.partition(" ")
            declared[name] = source.split()[0] if source.split() else ""

        assert declared.get("TORTOISE_LOOP_STALL_HARD_EXIT_S") == "fly-toml-env", (
            "the knob this PR ARMS is not declared `fly-toml-env` in "
            "fly-managed-secrets.txt, so `check-fly-machine-env.py` never "
            "asserts it against the running machine and the armed ceiling can "
            "silently disappear from production with every gate green "
            f"(declared: {declared.get('TORTOISE_LOOP_STALL_HARD_EXIT_S')!r})")

        env = tomllib.loads((root / "fly.toml").read_text(encoding="utf-8"))
        assert "TORTOISE_LOOP_STALL_HARD_EXIT_S" in (env.get("env") or {}), (
            "the manifest's `fly-toml-env` arm requires the name to be an "
            "ASSIGNED key in fly.toml's `[env]` table — otherwise the "
            "declaration asserts nothing")

        deploy = (root / ".github" / "workflows" / "deploy-hosted.yml"
                  ).read_text(encoding="utf-8")
        assert "TORTOISE_LOOP_STALL_HARD_EXIT_S" not in deploy, (
            "the deploy stages this name, which creates a Fly SECRET that "
            "shadows the versioned `[env]` value — the manifest's "
            "`fly-toml-env` arm fails on exactly that, and the app would no "
            "longer read the ceiling this PR ships")

    def test_the_derivation_names_an_operation_that_is_actually_on_the_loop(
            self):
        """#10585 review P2: the 600s derivation was sized against a premise the
        tree contradicts — and the stale preamble ~100 lines above it said the
        opposite of the new block.

        The derivation claimed "the longest BOUNDED synchronous operation that
        can run ON the loop … is the synchronous LLM call". At this head both
        hosted extraction lanes are submitted through ``_run_capture_bounded``
        (``_submit_off_loop`` -> ``_CAPTURE_EXECUTOR``) by the #3060 invariant,
        as are the turn write, its embeddings and the tenant vocabulary
        compile — so no model call blocks the hosted loop, and the arithmetic
        that followed ("ten single 60s calls, or five stages of two") modelled
        on-loop staging that no longer exists.

        The assertion is on the CLAIM, and it cross-checks the claim against
        the code it describes: the prose must name the real turn cap
        (``quota.MAX_SESSION_TURNS``, not the request model's 1000), must name
        the off-loop invariant, and both extraction lanes must still be
        submitted off-loop in ``hosted_api.py`` — the fact the prose depends
        on. The 600 is re-derived from the socket bounds rather than trusted.
        """
        import tomllib
        from pathlib import Path

        from tortoise import projection
        from tortoise.quota import MAX_SESSION_TURNS

        root = Path(__file__).resolve().parent.parent
        mon = (root / "tortoise" / "monitoring.py").read_text(encoding="utf-8")
        api = (root / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
        api_flat = " ".join(api.split())

        # ── the preamble the old text shipped, in the block that introduces
        # the SOFT knob (an operator sizes THAT knob from it).
        pre_start = mon.index("# WHY the default flipped")
        pre_end = mon.index("# The correct split, therefore:")
        preamble = " ".join(mon[pre_start:pre_end].split())
        assert "1000 turns" not in preamble, (
            "the preamble still claims up to 1000 turns: the window is capped "
            f"at MAX_SESSION_TURNS = {MAX_SESSION_TURNS} and refused above it")
        assert f"MAX_SESSION_TURNS = {MAX_SESSION_TURNS}" in preamble, (
            "the preamble must state the REAL turn cap it is reasoning about")
        assert "SYNCHRONOUSLY" not in preamble, (
            "the preamble still says the extractor is called synchronously on "
            "the loop — it is submitted through _run_capture_bounded (#3060)")

        # ── the derivation of the HARD ceiling.
        der_start = mon.index("DERIVED, not asserted")
        der_end = mon.index("LOOP_STALL_HARD_EXIT_S = 0.0")
        derivation = " ".join(mon[der_start:der_end].split())
        assert "and that operation is the synchronous LLM call" not in derivation, (
            "the ceiling is sized against an operation that is OFF the loop by "
            "the #3060 invariant — a reader then sizes the knob against work "
            "that is not there")
        assert "no model call runs on the loop" in derivation, (
            "the derivation must say plainly that the LLM bound does not set "
            "this ceiling for the deployment that arms it")
        assert "_run_capture_bounded" in derivation, (
            "and must name the submission that keeps it off the loop")
        assert "_socket_timeouts" in derivation and (
            "_DB_TIMEOUT_MAX_S" in derivation), (
            "what DOES block the loop is graph I/O; the derivation must name "
            "its bound rather than leave a number standing on air")

        # ── the facts the prose depends on, checked against the code.
        for lane in ("sdk._extract_session_llm", "sdk._extract_session_v2"):
            assert (f"await _run_capture_bounded( slot, {lane}" in api_flat
                    or f"await _run_capture_bounded( slot, _capture_worker({lane}" in api_flat), (
                f"{lane} is no longer submitted off-loop — the derivation's "
                "premise (and the #3060 invariant) no longer hold, so the "
                "prose must be re-derived, not silently kept")

        # ── re-derive the shipped 600 from the socket bounds it cites.
        with (root / "fly.toml").open("rb") as fh:
            shipped = float(tomllib.load(fh)["env"][
                "TORTOISE_LOOP_STALL_HARD_EXIT_S"])
        worst_on_loop = ((1 + projection._EMBEDDED_RETRY_COUNT)
                         * projection._DB_TIMEOUT_MAX_S)
        assert projection._DB_TIMEOUT_MAX_S == 60.0
        assert projection._DB_SOCKET_TIMEOUT_DEFAULT == 10.0
        assert shipped >= 5 * worst_on_loop, (
            f"the armed ceiling ({shipped:.0f}s) is no longer 5x the worst "
            f"bounded on-loop operation ({worst_on_loop:.0f}s): re-derive it")

    @pytest.mark.parametrize("lane", ["m2", "v2"])
    def test_deferred_capture_starts_and_extracts_off_the_event_loop(
            self, monkeypatch, tmp_path, force_sparse_tfidf, lane):
        """The watchdog bound assumes even a deferred retry leaves the loop."""
        import asyncio

        from tests.test_13134_capture_cache_fold import _drive_door
        from tortoise import hosted_api as ha
        from tortoise.sdk import TortoiseSDK

        seen = []
        start = ha._start_deferred_capture

        def observe(step):
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            seen.append((step, threading.current_thread(), loop))

        def mark(*args, **kwargs):
            observe("start")
            return start(*args, **kwargs)

        def extract(*args, **kwargs):
            observe("extract")
            return [], {"mode": lane, "errors": []}

        monkeypatch.setenv("TORTOISE_SESSION_EXTRACTOR", lane)
        monkeypatch.setattr(ha, "_start_deferred_capture", mark)
        target = "_extract_session_llm" if lane == "m2" else "_extract_session_v2"
        monkeypatch.setattr(TortoiseSDK, target, extract)

        sid = f"deferred-{lane}"
        denied = _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True)
        assert denied.receipt["extraction_mode"] == "deferred"
        assert seen == []

        _drive_door(monkeypatch, tmp_path, session_id=sid, record_tenant=True,
                    used=1, instance=denied.sdk, seam=denied.seam)
        assert [step for step, _, _ in seen] == ["start", "extract"]
        for step, thread, loop in seen:
            assert loop is None, (step, seen)
            assert thread in ha._CAPTURE_EXECUTOR._threads, (step, seen)

    def test_a_hard_ceiling_below_the_floor_is_reported_as_unclamped(
            self, monkeypatch, caplog):
        """#10585 review P2: the floor never protected the HARD ceiling, but
        the only message an operator got said it had been applied.

        Reachable shape: ``TORTOISE_LOOP_STALL_HARD_EXIT_S=5`` with the soft
        knob unset. ``threshold_s`` is taken from the ceiling (5s), then the
        destructive-path clamp raises it to the 180s floor and logs "… below
        the safe floor (180s) … clamping" — while the hard branch still
        compares ``age >= hard_exit_s`` (5s) and ``os._exit``s. So the last
        thing an operator read before walking away was that the process-killing
        path had been floored to 180s when it would fire after ~5s.

        ``stop_event`` is SET before the thread starts, so the watchdog body
        never runs: this drives the real ``exit_fn is None`` construction path
        (the clamp lives inside it) without arming ``os._exit`` in the runner.
        """
        import logging

        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "5")
        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        floor = monitoring._loop_stall_floor_s()
        assert floor > 5.0, "this test needs a ceiling below the floor"

        stop = threading.Event()
        stop.set()   # the body never runs => no os._exit in the test process
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="tortoise.monitoring"):
            thread = monitoring.start_stall_watchdog(stop_event=stop)
        assert thread is not None, "the ceiling must arm the watchdog"
        thread.join(timeout=5)
        assert not thread.is_alive()

        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "NOT clamped" in text, (
            "a ceiling armed below the floor exits at its ARMED value; the "
            f"log must say the floor does not apply to it. Got:\n{text}")
        assert "5.000s" in text, (
            "the message must name the value that actually exits")
        assert f"{floor:.0f}s" in text, (
            "and the floor it is being compared against")

    def test_the_module_contract_scopes_the_idle_gate_to_the_soft_path(self):
        """#10585 review P2: the #2850 gate contract AGED against the code.

        The block an operator reads before arming a PROCESS-KILLING knob
        (``monitoring.py``, above ``LOOP_STALL_EXIT_S``) said the self-kill
        "demands (a) N consecutive stale windows … (b) an IDLE WORKLOAD … and
        (c) at least one real heartbeat tick", and told the reader the
        in-process kill "cannot be relied on as wedge detection at all".
        Both are false for the mechanism this PR ships and ``fly.toml`` arms:
        the hard ceiling fires on the FIRST poll, deliberately does not consult
        the in-flight gauge, and runs before the ``min_ticks`` boot gate. A
        reader who lands here first was told to expect an idle gate this
        deployment does not apply — the belief the 97-minute outage sat behind,
        and the same defect already fixed in ``.env.example`` and in
        ``start_stall_watchdog``'s docstring but not in the file that DEFINES
        the knob.
        """
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent
               / "tortoise" / "monitoring.py").read_text(encoding="utf-8")
        lines = src.splitlines()

        start = next(i for i, line in enumerate(lines)
                     if "the in-process self-kill exists only as an operator "
                        "escape hatch" in line)
        end = next(i for i, line in enumerate(lines)
                   if line.startswith("LOOP_STALL_EXIT_S = 0.0"))
        assert end > start, (start, end)
        block = "\n".join(lines[start:end])

        assert "TORTOISE_LOOP_STALL_HARD_EXIT_S" in block, (
            "the gate contract must name the hard ceiling — it is the one the "
            "hosted deployment ARMS, and the contract is read before arming")
        assert "SOFT" in block, (
            "its three conditions describe the SOFT path only; unqualified "
            "they describe a mechanism production does not run")
        assert "IGNORE" in block or "ignore" in block, (
            "and must say what makes the hard ceiling different: it IGNORES "
            "the in-flight gauge, which is the whole point")
        assert "bypass" in block, (
            "naming the exemption explicitly is the fix: the hard ceiling "
            "bypasses the idle gate, not inherits it")

        # the second copy of the same false belief, in absolute form
        unqualified = [i for i, line in enumerate(lines)
                       if "cannot be relied on as wedge detection" in line]
        assert len(unqualified) == 1, unqualified
        assert "SOFT" in lines[unqualified[0]], (
            "that sentence is about the SOFT path; unqualified it denies the "
            "in-process detection fly.toml relies on")

    def test_the_call_site_contract_names_the_ceiling_the_deployment_arms(self):
        """#10585 review P2 (THIRD copy): the CALL SITE still described the
        pre-ceiling behaviour — in the file this PR edits.

        ``hosted_api._start_liveness`` is where the hosted deployment arms the
        watchdog, and the comment above that call said it "returns None" with
        ``TORTOISE_LOOP_STALL_EXIT_S`` unset, and that enabling it "also
        requires 3 consecutive stale windows and an idle workload". Both are
        false for the shape production runs: ``fly.toml`` ``[env]`` arms
        ``TORTOISE_LOOP_STALL_HARD_EXIT_S=600`` while leaving its sibling
        unset, so that call does NOT return None, and the hard branch consults
        neither the hysteresis nor the in-flight gauge.

        The identical defect was fixed in ``.env.example``, in
        ``monitoring.py``'s gate contract and in ``start_stall_watchdog``'s
        docstring; this is the copy a reader hits while asking the most
        operational question there is — "what does the hosted deployment
        actually arm?" — and it is the file, and the call, that does the arming.
        """
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent
               / "tortoise" / "hosted_api.py").read_text(encoding="utf-8")
        lines = src.splitlines()

        call = next(i for i, line in enumerate(lines)
                    if "app.state._loop_watchdog = start_stall_watchdog(" in line)
        # Slice from the COMMENT BLOCK that introduces this call, not from 40
        # lines up: the enclosing docstring already names the ceiling, and a
        # slice that swallows it would make the assertions below pass on the
        # pre-fix tree (verified by reverting the fix and re-running).
        lead = next(i for i, line in enumerate(lines)
                    if i < call
                    and "DISABLED BY DEFAULT (#2850 review P0):" in line)
        block = "\n".join(lines[lead:call])
        assert len(block) > 100, block

        assert "TORTOISE_LOOP_STALL_HARD_EXIT_S" in block, (
            "the call site must name the knob the hosted deployment ARMS: a "
            "reader asking what production runs was told only about its "
            "sibling, which is unset there")
        assert "SOFT" in block, (
            "the stale-window and idle-workload conditions describe the SOFT "
            "path only; unqualified they describe a mechanism production does "
            "not run")
        assert "does NOT return None" in block, (
            "and must state the exemption plainly: with only the soft knob "
            "unset this call does NOT return None — the hard ceiling arms it")
        assert "bypass" in block, (
            "naming the exemption explicitly is the fix: the hard ceiling "
            "BYPASSES the idle gate, it does not inherit it")

        # The same false belief, one level down: LOOP_STALE_AFTER's own
        # rationale said the destructive self-kill is "gated on an idle
        # workload" with no path qualifier.
        src_mon = (Path(__file__).resolve().parent.parent
                   / "tortoise" / "monitoring.py").read_text(encoding="utf-8")
        mon_lines = src_mon.splitlines()
        stale_end = next(i for i, line in enumerate(mon_lines)
                         if line.startswith("LOOP_STALE_AFTER = "))
        stale_block = "\n".join(mon_lines[max(0, stale_end - 30):stale_end])
        gated = [i for i, line in enumerate(mon_lines)
                 if "gated on an idle workload" in line
                 and i < stale_end and i >= max(0, stale_end - 30)]
        assert gated, "LOOP_STALE_AFTER's rationale no longer states the gate"
        assert "SOFT" in stale_block and (
            "TORTOISE_LOOP_STALL_HARD_EXIT_S" in stale_block), (
            "LOOP_STALE_AFTER's rationale must scope its idle-gate claim to "
            "the SOFT path and name the hard ceiling that bypasses it")

    def test_the_projection_socket_block_names_the_knob_that_sizes_the_ceiling(self):
        """#10585 review P2 (SIXTH copy): the socket-timeout rationale still
        sent the operator to the SOFT knob.

        ``projection._socket_timeouts``' rationale — the block an operator
        arrives at from ``.env.example``'s pointer — invited a tighter
        "loop-stall ceiling" by pairing a lower read timeout with a lower
        ``TORTOISE_LOOP_STALL_EXIT_S``, and closed with an UNQUALIFIED "self-kill
        is OPT-IN and disabled by default". Both are wrong for the shipped
        deployment: the knob that SIZES a loop-stall ceiling, and the ONLY one
        ``fly.toml`` ``[env]`` arms, is ``TORTOISE_LOOP_STALL_HARD_EXIT_S``,
        while its soft sibling is deliberately unset there — so the block handed
        an operator tuning this timeout the mechanism production does not run,
        and read as "nothing is armed" for the deployment that ships the file.

        Same defect class, same fix shape as the five copies already corrected
        (``.env.example``, the gate contract, ``start_stall_watchdog``'s
        docstring, ``hosted_api._start_liveness``, ``LOOP_STALE_AFTER``). This
        one was missed because it lives outside ``monitoring.py``.
        """
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent
               / "tortoise" / "projection" / "__init__.py").read_text(
                   encoding="utf-8")
        lines = src.splitlines()

        end = next(i for i, line in enumerate(lines)
                   if line.startswith("_DB_CONNECT_TIMEOUT_DEFAULT = "))
        start = next(i for i, line in enumerate(lines)
                     if i < end
                     and "liveness budget; it is now configurable" in line)
        assert end > start, (start, end)
        block = "\n".join(lines[start:end])
        assert len(block) > 200, block

        assert "TORTOISE_LOOP_STALL_HARD_EXIT_S" in block, (
            "the socket-timeout rationale must name the knob that SIZES the "
            "loop-stall ceiling and that the hosted deployment ARMS: pointing "
            "an operator at its sibling hands them the knob production does "
            "not run")
        assert "SOFT" in block, (
            "the idle-gated conditions describe the SOFT path only; "
            "unqualified they describe a mechanism this deployment does not run")
        assert "DISABLED BY DEFAULT" in block and "PRODUCT" in block, (
            "\"self-kill is OPT-IN and disabled by default\" must be scoped to "
            "the PRODUCT default — unqualified it reads as \"nothing is armed\" "
            "for the deployment that ships this file, which arms 600s")
        assert "bypass" in block.lower(), (
            "and must say what makes the ceiling different: it BYPASSES the "
            "in-flight gauge, which is the whole point of arming it")

    def test_the_test_session_pin_BEATS_an_ambient_hard_ceiling(self, monkeypatch):
        """#10585 review P3: the pin must OVERRIDE an ambient value, not defer.

        ``tests/conftest.py`` must pin ``TORTOISE_LOOP_STALL_HARD_EXIT_S=0``:
        the watchdog ``os._exit``s the process, and the HARD ceiling is the
        DELIBERATE exception to the idle gate — it exits with a request in
        flight — so it kills a test runner mid-test. ``fly.toml`` and
        ``.env.example`` both document ``600``, and a developer who exported
        either is exactly the case ``setdefault`` does NOT cover: it writes only
        when the key is ABSENT, so it pins nothing in the case it exists for.

        So the assertion is on the EFFECT of the session pin with an ambient
        value present, not on the source text (which previously pinned the one
        construct that cannot do this job — the finding this test fixes). The
        pin statement is read out of ``conftest.py`` and EXECUTED, so a
        ``setdefault`` fails here.
        """
        import os
        from pathlib import Path

        conftest = (Path(__file__).resolve().parent
                    / "conftest.py").read_text(encoding="utf-8")
        pin = [line for line in conftest.splitlines()
               if "os.environ" in line
               and "TORTOISE_LOOP_STALL_HARD_EXIT_S" in line]
        assert len(pin) == 1, (
            f"expected exactly one session pin for the hard ceiling, got {pin!r}")

        # The shipped `fly.toml`/`.env.example` value, as a developer who
        # exported either would carry it into the session.
        monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", "600")
        exec(compile(pin[0], "<tests/conftest.py hard-ceiling pin>", "exec"),
             {"os": os})

        assert os.environ["TORTOISE_LOOP_STALL_HARD_EXIT_S"] == "0", (
            "an ambient TORTOISE_LOOP_STALL_HARD_EXIT_S survived the session "
            "pin: `setdefault` writes only when the key is ABSENT, so the next "
            "test that arms the watchdog os._exit()s the runner instead of "
            "exercising it")

    def test_hard_ceiling_parser_is_fail_closed(self, monkeypatch):
        """Every unusable value must DISABLE the ceiling (fail closed) — a
        parsed-but-unusable ceiling is the restart-loop this file guards."""
        for raw in ("", "   ", "banana", "nan", "NaN", "inf", "-inf", "-1", "0"):
            monkeypatch.setenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raw)
            assert monitoring._loop_stall_hard_exit_s() == 0.0, raw
        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)
        assert monitoring._loop_stall_hard_exit_s() == 0.0

    def test_requires_consecutive_stale_windows(self):
        """#2850 review P2: a single stale sample must not exit the process."""
        import threading
        import time

        fired: list = []
        stop = threading.Event()
        windows = 5
        thread = self._arm(fired, stop, consecutive_windows=windows,
                           poll_interval=0.08)
        try:
            time.sleep(0.25)  # ~3 windows in — not enough
            assert fired == [], "watchdog fired before the hysteresis window"
            deadline = time.monotonic() + 5.0
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            stop.set()
            thread.join(timeout=2)
        assert fired == [1]

    def test_in_flight_workload_vetoes_the_kill(self):
        """#2850 review P0: the app legitimately blocks the loop for tens of
        seconds doing synchronous work. It is not a wedge, and the process must
        not be killed while a request is in flight.

        This is the exact production shape: one request blocks the loop past
        any heartbeat threshold while other tenants are waiting on that machine.
        """
        import threading
        import time

        fired: list = []
        stop = threading.Event()
        thread = self._arm(fired, stop, consecutive_windows=1)
        monitoring.workload_enter()  # the blocking request is in flight
        try:
            time.sleep(0.6)  # ~3x the threshold, with the heartbeat frozen
            assert fired == [], (
                "watchdog killed the process while a request was in flight")
        finally:
            monitoring.workload_exit()
            stop.set()
            thread.join(timeout=2)

    def test_sync_on_loop_block_far_longer_than_threshold_is_not_killed_by_default(
            self, monkeypatch):
        """#2850 review P0 regression: the shipped default must survive a
        request that legitimately blocks the loop far past any plausible
        threshold.

        #10585 review P2: this docstring used to say ``_capture_session_impl``
        runs the extractor and thousands of DB round trips ON the loop. It does
        not (they are on the capture pool, #3060/#3551) — but a synchronous
        block on the loop is still the shape the DEFAULT must be safe against,
        so the scenario stands and only the premise moved.
        """
        monkeypatch.delenv("TORTOISE_LOOP_STALL_HARD_EXIT_S", raising=False)

        import asyncio
        import threading
        import time

        monkeypatch.delenv("TORTOISE_LOOP_STALL_EXIT_S", raising=False)
        fired: list = []

        # (a) The default does not even arm a killer.
        assert monitoring.start_stall_watchdog(exit_fn=fired.append) is None
        assert monitoring._loop_stall_threshold() == 0.0

        # (b) And if an operator DID arm one, in-flight work still vetoes it.
        stop = threading.Event()
        thread = self._arm(fired, stop, consecutive_windows=1)
        monitoring.workload_enter()
        try:
            async def _sync_block():
                time.sleep(0.7)  # synchronous: the event loop cannot tick

            asyncio.run(_sync_block())
            assert fired == [], "killed the process during legitimate on-loop work"
        finally:
            monitoring.workload_exit()
            stop.set()
            thread.join(timeout=2)

    def test_does_not_judge_before_a_real_heartbeat_tick(self):
        """#2850 review P2: the startup tick is synthetic. Until the real
        ``loop_heartbeat_task`` has ticked, a slow BOOT (unbounded synchronous
        DB work before the socket is bound) must not be mistaken for a wedge."""
        import threading
        import time

        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring.heartbeat_record()  # ONLY the synthetic startup tick
        thread = monitoring.start_stall_watchdog(
            0.05, exit_fn=fired.append, stop_event=stop, poll_interval=0.02,
            consecutive_windows=1)
        try:
            time.sleep(0.4)
            assert fired == [], "watchdog judged a loop that never ticked"
            monitoring.heartbeat_record()  # the real task finally ticks
            deadline = time.monotonic() + 5.0
            while not fired and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            stop.set()
            thread.join(timeout=2)
        assert fired == [1], "watchdog never armed after a real tick"

    def test_does_not_fire_on_a_healthy_loop(self):
        """#2850 item 5 — the required negative: a ticking loop must survive."""
        import threading
        import time

        fired: list = []
        stop = threading.Event()

        def _ticker() -> None:
            while not stop.is_set():
                monitoring.heartbeat_record()
                time.sleep(0.02)

        ticker = threading.Thread(target=_ticker, name="test-hb-ticker", daemon=True)
        ticker.start()
        thread = monitoring.start_stall_watchdog(
            0.4, exit_fn=fired.append, stop_event=stop, poll_interval=0.05)
        assert thread is not None
        try:
            time.sleep(1.2)  # ~3x the threshold, with the heartbeat kept fresh
        finally:
            stop.set()
            thread.join(timeout=2)
        assert fired == [], f"watchdog fired on a healthy loop: {fired}"

    def test_watchdog_stops_on_shutdown_not_on_a_stale_heartbeat(self):
        """A clean shutdown cancels the heartbeat task, which makes the
        heartbeat legitimately stale. ``stop_event`` is what keeps the
        watchdog from killing the process mid-drain."""
        import threading
        import time

        fired: list = []
        stop = threading.Event()
        monitoring._reset_heartbeat()
        thread = monitoring.start_stall_watchdog(
            0.3, exit_fn=fired.append, stop_event=stop, poll_interval=0.05)
        stop.set()
        time.sleep(1.0)
        assert fired == []
        assert not thread.is_alive()

    def test_destructive_threshold_floor_is_shared_with_the_env_path(self):
        """The programmatic floor reuses the env parser's minimum so the two
        cannot drift (round-4 review P2)."""
        assert monitoring._loop_stall_floor_s() == max(
            monitoring.LOOP_STALL_EXIT_FLOOR_S,
            monitoring.LOOP_STALE_AFTER * 2.0)

    def test_programmatic_subsecond_threshold_is_floored_on_the_destructive_path(
            self, monkeypatch):
        """Round-4 review P2: a FINITE but absurd programmatic threshold
        (``1e-9``) passed the isfinite/<=0 guard and armed the DESTRUCTIVE
        default. ``poll_interval = max(0.1, min(2.0, threshold/4))`` then fired
        ``os._exit`` after ~0.3s of a stale heartbeat — a GC pause becomes a
        crash loop. With ``exit_fn=None`` the threshold must be floored; an
        injected ``exit_fn`` (the test seam) keeps its exact value.
        """
        import threading
        import time

        monitoring._reset_heartbeat()
        monitoring._reset_workload()
        monitoring.heartbeat_record()  # synthetic startup tick
        monitoring.heartbeat_record()  # a real loop_heartbeat_task tick
        exited: list = []
        # Never let the destructive default actually kill pytest: the watchdog
        # reads ``os._exit`` off the module, so patch that seam (monkeypatch
        # restores it).
        monkeypatch.setattr(monitoring.os, "_exit",
                            lambda code=0: exited.append(code))
        stop = threading.Event()
        thread = monitoring.start_stall_watchdog(1e-9, stop_event=stop)
        assert thread is not None, "a finite positive threshold must still arm"
        try:
            time.sleep(0.8)
            assert exited == [], (
                "a 1e-9s threshold exited the process in under a second; the "
                "destructive default must be floored to the safe minimum")
        finally:
            stop.set()
            thread.join(timeout=2)


def test_oserror_branch_classification():
    """#1565 review: pin the OSError-branch classification — builtin
    TimeoutError is an OSError subclass but must NOT be retried (a hung DB
    stays hung); ConnectionRefusedError and socket.gaierror (DNS) ARE the
    transient connect class the retry targets (a startup DNS race)."""
    import socket

    from tortoise.monitoring import _is_transient_connect_error

    assert _is_transient_connect_error(ConnectionRefusedError()) is True
    assert _is_transient_connect_error(socket.gaierror()) is True
    assert _is_transient_connect_error(TimeoutError()) is False
    assert _is_transient_connect_error(TimeoutError()) is False
    assert _is_transient_connect_error(RuntimeError()) is False


def test_event_retention_interval_validation(monkeypatch):
    """Round-4 review P2 (PRE-EXISTING): the retention interval must be a
    POSITIVE whole number of seconds. ``0``/``-1`` make ``asyncio.sleep()``
    return immediately in the hosted retention loop and the SDK purge gate
    ``now - _EVENT_PURGE_LAST < interval`` always false (a DELETE on every
    ``poll_events``). A non-numeric value raised out of the SDK poll."""
    from tortoise.monitoring import (
        EVENT_RETENTION_INTERVAL_DEFAULT_S,
        event_retention_interval,
    )

    monkeypatch.delenv("TORTOISE_EVENT_RETENTION_INTERVAL", raising=False)
    assert event_retention_interval() == EVENT_RETENTION_INTERVAL_DEFAULT_S

    monkeypatch.setenv("TORTOISE_EVENT_RETENTION_INTERVAL", "900")
    assert event_retention_interval() == 900

    for raw in ("0", "-1", "-3600", "oops", "3.5", "", "   "):
        monkeypatch.setenv("TORTOISE_EVENT_RETENTION_INTERVAL", raw)
        assert event_retention_interval() == EVENT_RETENTION_INTERVAL_DEFAULT_S, raw


# ═══════════════════════════════════════════════════════════════════════════
# #12477 — the loop-block EVIDENCE channel and the windowed breach read
# ═══════════════════════════════════════════════════════════════════════════


class TestServedProgressCoercion:
    """A registered reader is APP CODE: its value must never reach a comparison raw.

    Round 3's mutation check (forwarding ``last_served_age_s`` verbatim) left the
    suite green, so the listener's guard was not actually enforced by a test.
    """

    @pytest.fixture(autouse=True)
    def _clean(self):
        yield
        monitoring.set_served_progress_source(None)

    def test_a_non_numeric_age_is_unmeasured_not_forwarded(self):
        monitoring.set_served_progress_source(lambda: {"last_served_age_s": "nope"})
        got = monitoring.served_progress()
        assert got["last_served_age_s"] is None
        assert got["error"] and "not a number" in got["error"]

    def test_a_numeric_string_is_coerced_rather_than_rejected(self):
        """A usable number in a string is still a usable number — the guard is
        about values that cannot be compared, not about JSON tidiness."""
        monitoring.set_served_progress_source(lambda: {"last_served_age_s": "12"})
        got = monitoring.served_progress()
        assert got["last_served_age_s"] == 12.0
        assert got["error"] is None

    def test_non_finite_and_negative_ages_are_unmeasured(self):
        for bad in (float("nan"), float("inf"), -1.0, {"x": 1}, [1]):
            monitoring.set_served_progress_source(
                lambda bad=bad: {"last_served_age_s": bad})
            got = monitoring.served_progress()
            assert got["last_served_age_s"] is None, bad
            assert got["error"], bad

    def test_a_valid_age_survives_the_coercion(self):
        monitoring.set_served_progress_source(lambda: {"last_served_age_s": 3.5,
                                                       "served": 7})
        got = monitoring.served_progress()
        assert got["last_served_age_s"] == 3.5
        assert got["served"] == 7
        assert got["error"] is None

    def test_a_bad_age_never_breaks_the_listener(self):
        """The dark-check class: a raise inside `do_GET` answers NOTHING."""
        monitoring.heartbeat_record()
        monitoring.set_served_progress_source(lambda: {"last_served_age_s": "nope"})
        server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
        try:
            status, body = _http_get(server.server_address[1])
        finally:
            monitoring.stop_health_listener()
        assert status in (200, 503), body
        payload = json.loads(body)
        assert payload["status"] in ("ok", "stale")


class TestLoopBlockEvidence:
    """The wedge must leave an artifact the NEXT lane can read.

    Measured 2026-11-13 (tortoise#12477): a 600 s wedge was ended by
    ``TORTOISE_LOOP_STALL_HARD_EXIT_S`` and left NO trace — no stack, no file,
    no counter — so the cause was unobtainable and the next occurrence would
    have shipped the same way. These tests pin the artifact: the blocked loop
    thread's own stack, in memory for ``/health`` and on disk for after the
    restart.
    """

    @pytest.fixture(autouse=True)
    def _clean(self, tmp_path, monkeypatch):
        monitoring._reset_loop_blocks()
        monkeypatch.delenv("TORTOISE_LOOP_BLOCK_RECORD", raising=False)
        monkeypatch.delenv("TORTOISE_EVENT_LOG_BASE_DIR", raising=False)
        monkeypatch.delenv("TORTOISE_LOOP_BLOCK_SAMPLE_AFTER_S", raising=False)
        yield
        monitoring._reset_loop_blocks()

    def test_a_capture_names_the_blocking_frame(self):
        """The stack of the BLOCKED thread, innermost frame first at the end.

        ``frames`` is what an operator reads: the handler and the blocking call
        are the whole answer to \"what stalled the loop\", and a capture that
        only says \"it was slow\" is the instrument this issue replaces.
        """
        box: dict = {}

        def _blocked_callee():
            box["event"] = monitoring.record_loop_block(
                age_s=3.5, frames=sys._getframe())

        def _blocked_caller():
            _blocked_callee()

        _blocked_caller()
        event = box["event"]
        assert event["loop_age_s"] == 3.5
        assert any("_blocked_callee" in f for f in event["frames"]), event
        assert any("_blocked_caller" in f for f in event["frames"]), event
        report = monitoring.loop_block_report()
        assert report["episodes"] == 1
        assert report["last"]["loop_age_s"] == 3.5

    def test_the_capture_is_persisted_and_survives_a_restart(self, tmp_path):
        """The point of the file: the evidence outlives the ``os._exit``.

        A process that dies of a wedge cannot report it, so the record must be
        readable by the NEXT process — this simulates that by clearing the
        in-memory state and loading the persisted line, exactly as
        ``_start_liveness`` does at boot.
        """
        path = tmp_path / "loop-blocks.jsonl"
        os.environ["TORTOISE_LOOP_BLOCK_RECORD"] = str(path)
        try:
            monitoring.record_loop_block(age_s=11.0, frames=sys._getframe())
            assert path.exists()
            lines = [ln for ln in path.read_text().splitlines() if ln.strip()]
            assert len(lines) == 1
            persisted = json.loads(lines[0])
            assert persisted["loop_age_s"] == 11.0

            monitoring._reset_loop_blocks()
            loaded = monitoring.load_persisted_loop_block()
            assert loaded is not None, "the record must be readable after a restart"
            assert loaded["loop_age_s"] == 11.0
            assert monitoring.loop_block_report()["last"]["loop_age_s"] == 11.0
        finally:
            os.environ.pop("TORTOISE_LOOP_BLOCK_RECORD", None)

    def test_the_record_is_bounded(self, tmp_path, monkeypatch):
        """An unbounded diagnostic is a new way to fill the journal's volume."""
        path = tmp_path / "loop-blocks.jsonl"
        os.environ["TORTOISE_LOOP_BLOCK_RECORD"] = str(path)
        monkeypatch.setattr(monitoring, "LOOP_BLOCK_RECORD_MAX_BYTES", 2048)
        monkeypatch.setattr(monitoring, "LOOP_BLOCK_RECORD_MAX_LINES", 20)
        try:
            for i in range(60):
                monitoring.record_loop_block(age_s=1.0 + i / 1000.0,
                                             frames=sys._getframe())
            assert path.stat().st_size <= 4096, path.stat().st_size
            assert monitoring.loop_block_report()["persist_error"] is None
        finally:
            os.environ.pop("TORTOISE_LOOP_BLOCK_RECORD", None)

    def test_an_unwritable_record_is_reported_not_silently_absent(
            self, tmp_path):
        """An unread artifact and a clean run must not read the same."""
        os.environ["TORTOISE_LOOP_BLOCK_RECORD"] = str(tmp_path / "nope" / "x.jsonl")
        try:
            monitoring.record_loop_block(age_s=1.0, frames=sys._getframe())
            report = monitoring.loop_block_report()
            assert report["persist_error"], report
        finally:
            os.environ.pop("TORTOISE_LOOP_BLOCK_RECORD", None)

    def test_no_configured_path_is_reported_as_null(self):
        report = monitoring.loop_block_report()
        assert report["persist_path"] is None
        assert report["persist_error"] is None

    def test_a_block_in_the_hysteresis_band_is_not_yet_a_capture(self, monkeypatch):
        """The band is the CLOSE point, never the OPEN point.

        Measured before this test existed: with ``threshold_s=5`` a legitimate
        3 s pass was captured on EVERY pass (10 captures and 10 WARNINGs in 2 s),
        because the episode opened at ``threshold/2``. Round 3's mutation check
        (deleting the open-at-threshold guard) left the whole suite green, so the
        property is pinned here against the sampler's own clock rather than
        against a live sleep race.
        """
        monitoring._reset_loop_blocks()
        # 3.0 s: above threshold/2 (2.5), below the threshold (5.0)
        monkeypatch.setattr(monitoring, "loop_heartbeat_age", lambda: 3.0)
        stop = threading.Event()
        sampler = monitoring.start_loop_block_sampler(
            threshold_s=5.0, poll_interval=0.02, stop_event=stop)
        try:
            time.sleep(0.3)
        finally:
            stop.set()
            sampler.join(timeout=2)
        assert monitoring.loop_block_report()["episodes"] == 0, (
            "an age inside the hysteresis band must not open an episode")

    def test_an_age_past_the_threshold_IS_captured(self, monkeypatch):
        """The control: same seam, age past the threshold."""
        monitoring._reset_loop_blocks()
        monkeypatch.setattr(monitoring, "loop_heartbeat_age", lambda: 6.0)
        stop = threading.Event()
        sampler = monitoring.start_loop_block_sampler(
            threshold_s=5.0, poll_interval=0.02, stop_event=stop)
        try:
            time.sleep(0.3)
        finally:
            stop.set()
            sampler.join(timeout=2)
        report = monitoring.loop_block_report()
        assert report["episodes"] >= 1
        assert report["last"]["loop_age_s"] >= 5.0

    def test_the_sampler_captures_a_blocked_loop_and_not_a_healthy_one(self):
        """End-to-end over the real sampler: one episode, one capture.

        A healthy (ticking) loop produces NOTHING; a blocked one produces one
        capture. This is the property that makes the artifact trustworthy —
        a sampler that fires on a healthy process would fill the record with
        noise and name the wrong code.
        """
        import asyncio

        loop_thread_ident = threading.get_ident()
        stop = threading.Event()
        thread = monitoring.start_loop_block_sampler(
            loop_thread_ident=loop_thread_ident, threshold_s=0.2,
            poll_interval=0.05, stop_event=stop)
        assert thread is not None
        try:
            # healthy: the heartbeat keeps ticking (the real task, on this loop)
            async def _tick_for_a_moment():
                task = asyncio.ensure_future(monitoring.loop_heartbeat_task(0.05))
                await asyncio.sleep(0.5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

            asyncio.run(_tick_for_a_moment())
            assert monitoring.loop_block_report()["episodes"] == 0, (
                "a ticking loop must not be recorded as blocked")
            # blocked: stop ticking and hold the thread
            stop_ticking_age = time.monotonic() - 5.0
            monitoring.heartbeat_record(at=stop_ticking_age)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if monitoring.loop_block_report()["episodes"]:
                    break
                time.sleep(0.05)
            report = monitoring.loop_block_report()
            assert report["episodes"] >= 1, report
            assert report["max_age_s"] >= 0.2
        finally:
            stop.set()


class TestWaitBoundBreachWindow:
    """#12477: the windowed read beside the cumulative counter (#10602)."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        monitoring.reset_wait_bound_breach_window()
        monkeypatch.delenv("TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S", raising=False)
        yield
        monitoring.reset_wait_bound_breach_window()

    def test_the_window_counts_only_recent_breaches(self):
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_REST)
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_MCP)
        # ⚠️ The window is BUCKET-granular (±one bucket, 10 s) by design — the
        # bucket dict is what keeps a per-request denominator O(1) and bounded —
        # so the "old" stamp is placed a whole extra bucket beyond the edge.
        monitoring.record_wait_bound_breach_recent(
            monitoring.WAIT_BOUND_SURFACE_REST,
            at=time.monotonic() - (monitoring.WAIT_BOUND_HEALTH_WINDOW_S + 30))
        window = monitoring.wait_bound_breach_window()
        assert window["total"] == 2, window
        assert window["by_surface"]["mcp"] == 1
        assert window["refusing"] is None, (
            "two refusals with no attempts recorded is below the sample floor — "
            "reported, not decided")
        assert window["last_breach_age_s"] is not None
        assert window["error"] is None

    def test_a_disabled_window_is_not_a_measured_zero(self):
        window = monitoring.wait_bound_breach_window(0)
        assert window["enabled"] is False
        assert window["total"] == 0

    def test_the_cumulative_counter_keeps_its_meaning_and_its_shape(self):
        """#12477 review P0: the counter's SHAPE is a pinned contract.

        ``test_10602_wait_bound_breach_visible`` asserts the exact key set of
        this channel, and ``monitoring.metrics()`` republishes it on `/metrics`.
        The windowed read is therefore a SEPARATE resolver, not an extra key
        here — a shape that drifts under an unrelated reader is how a metric
        contract breaks without anyone changing the metric.
        """
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_REST)
        counts = monitoring.wait_bound_breach_counts()
        assert set(counts) == {"total", "by_surface", "error"}
        assert counts["total"] >= 1
        assert counts["by_surface"]["rest"] >= 1
        assert monitoring.wait_bound_breach_window()["total"] >= 1

    def test_the_verdict_is_independent_of_traffic_VOLUME(self):
        """⛔ THE DEFECT THIS TERM HAD TWICE, and the test that pins the fix.

        The repo's own designed breach rate is ~2.1% of calls (#10185: p99
        22,476 ms against a 10 s bound). Both previous designs were functions of
        volume, and both were measured wrong in opposite directions:

        * a COUNT (10 per 120 s) is blind at 3.5 refusals/min and red at 17/min;
        * a DENSITY (6 of 12 buckets) reds a HEALTHY box as traffic rises — a
          bucket fills if ANY call breaches, so at 2.1% the chance a bucket
          fills is 1-(1-0.021)^N per 10 s: 20% of polls at 120 calls/min, 92% at
          300, 100% at 600 (crossover ~3.3 req/s). That fails every deploy.

        A SHARE is invariant: ~2.1% of traffic refused is ~2.1% at 1 req/s and
        at 100 req/s. This test walks both traffic levels at the designed rate
        and asserts the verdict does not move.
        """
        for attempts in (200, 2000):
            monitoring.reset_wait_bound_breach_window()
            breaches = max(1, round(attempts * 0.021))
            for _ in range(attempts):
                monitoring.record_wait_bound_attempt("rest")
            for _ in range(breaches):
                monitoring.record_wait_bound_breach_recent("rest")
            window = monitoring.wait_bound_breach_window()
            assert window["attempts"] == attempts
            assert window["share"] < monitoring.WAIT_BOUND_HEALTH_MIN_SHARE
            assert window["refusing"] is False, (
                f"a {window['share']:.3f} refusal share over {attempts} requests "
                f"is the designed slow-call tail, not a failure")
        # the same ratio at a low volume, where 2.1% rounds to a fraction
        monitoring.reset_wait_bound_breach_window()
        for _ in range(500):
            monitoring.record_wait_bound_attempt("rest")
        for _ in range(10):
            monitoring.record_wait_bound_breach_recent("rest")
        window = monitoring.wait_bound_breach_window()
        assert window["share"] == 0.02
        assert window["refusing"] is False

    def test_a_plane_refusing_MOST_of_what_it_is_offered_is_the_verdict(self):
        """#12477's measured shape: every authenticated data request refused.

        Measured 2026-11-13T20:06-20:12Z: `/v1/search` and `/v1/points` 504 at
        12-19 s while `wait_bound_breaches.total` ran 199 -> 256 in ~4 min. That
        is a refusal SHARE near 1, which the term must call red at ANY volume —
        including the low-traffic shape of the FIRST trace (3.5 refusals/min),
        which a count threshold missed entirely.
        """
        for attempts, breaches in ((6, 5), (60, 50), (600, 540)):
            monitoring.reset_wait_bound_breach_window()
            for _ in range(attempts):
                monitoring.record_wait_bound_attempt("rest")
            for _ in range(breaches):
                monitoring.record_wait_bound_breach_recent("rest")
            window = monitoring.wait_bound_breach_window()
            assert window["refusing"] is True, (
                f"{breaches}/{attempts} refused must be red; got {window}")

    def test_too_small_a_sample_is_not_a_verdict(self):
        """1 refusal out of 1 attempt is a share of 1.0 and says nothing.

        A red needs a denominator worth dividing by, or a single cold-start
        request reds the machine.
        """
        monitoring.record_wait_bound_attempt("rest")
        monitoring.record_wait_bound_breach_recent("rest")
        window = monitoring.wait_bound_breach_window()
        assert window["share"] == 1.0
        assert window["refusing"] is None, (
            "below the attempt floor the share is reported, never decided")

    def test_a_quiet_box_with_no_traffic_never_reds(self):
        window = monitoring.wait_bound_breach_window()
        assert window["attempts"] == 0
        assert window["share"] is None
        assert window["refusing"] is None


class TestRefusalThresholdEnv:
    """The env knobs are USER INPUT read on the liveness path — never a raise."""

    def test_a_SPORADIC_tail_over_a_busy_minute_is_not_the_verdict(self):
        """The designed 2.1% slow-call tail, at the traffic level that broke the
        two earlier designs of this term.

        This test exists because the DENSITY version was measured WRONG here: a
        bucket fills if any call in it breaches, so at ~2.1% and ~120 calls/min a
        healthy box crossed "6 buckets" on ~20% of polls (92% at 300/min). The
        SHARE is ~2.1% at every volume, so the assertion is now about the ratio.
        """
        attempts, breaches = 240, 5      # 240 calls in the window, 2.1% refused
        for _ in range(attempts):
            monitoring.record_wait_bound_attempt("rest")
        now = time.monotonic()
        for i in range(breaches):
            monitoring.record_wait_bound_breach_recent(
                "rest", at=now - (i + 1) * 12.0)
        window = monitoring.wait_bound_breach_window()
        assert window["attempts"] == attempts
        assert window["total"] == breaches
        assert window["buckets"] == breaches, (
            "spread across the window, one breach per bucket — the shape that "
            "filled most buckets once traffic rose")
        assert window["share"] <= 0.03
        assert window["refusing"] is False, window

    def test_a_SUSTAINED_refusal_stream_is_the_verdict(self):
        """A plane refusing MOST of what it is offered, at any volume.

        Both incident traces are this shape: 3.5 refusals/min and 17/min look
        completely different as counts and identical as shares.
        """
        for attempts in (8, 80):
            monitoring.reset_wait_bound_breach_window()
            for _ in range(attempts):
                monitoring.record_wait_bound_attempt("rest")
            for _ in range(attempts - 1):
                monitoring.record_wait_bound_breach_recent("rest")
            window = monitoring.wait_bound_breach_window()
            assert window["share"] >= 0.8
            assert window["refusing"] is True, window

    def test_the_cumulative_counter_still_never_gains_a_verdict_key(self):
        """`counts()` stays a NUMBER; the verdict lives in the window resolver."""
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_MCP)
        assert set(monitoring.wait_bound_breach_counts()) == {
            "total", "by_surface", "error"}

    def test_an_infinite_threshold_does_not_escape_the_resolver(self, monkeypatch):
        """``inf`` is the intuitive way to write "no limit" and it used to raise
        ``OverflowError`` out of a resolver that promises it never raises —
        which the listener then reported as a permanent 503 on a HEALTHY box
        (measured on this branch before this test existed)."""
        for var in ("TORTOISE_WAIT_BOUND_HEALTH_MIN_ATTEMPTS",):
            monkeypatch.setenv(var, "inf")
            window = monitoring.wait_bound_breach_window()
            assert window["error"] is None, window
            assert window["refusing"] is None
        monkeypatch.setenv("TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE", "inf")
        window = monitoring.wait_bound_breach_window()
        assert window["error"] is None, window
        assert window["min_share"] == monitoring.WAIT_BOUND_HEALTH_MIN_SHARE
        assert monitoring.wait_bound_health_min_attempts() == (
            monitoring.WAIT_BOUND_HEALTH_MIN_ATTEMPTS)

    def test_a_share_above_one_is_refused_not_trusted(self, monkeypatch):
        """A share is a fraction; ``5`` would make the term unreachable forever
        while looking like a stricter setting."""
        monkeypatch.setenv("TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE", "5")
        assert (monitoring.wait_bound_health_min_share()
                == monitoring.WAIT_BOUND_HEALTH_MIN_SHARE)
        for _ in range(10):
            monitoring.record_wait_bound_attempt("rest")
        for _ in range(9):
            monitoring.record_wait_bound_breach_recent("rest")
        window = monitoring.wait_bound_breach_window()
        assert window["share"] == 0.9
        assert window["refusing"] is True, "a 90% refusal share is a failure"

    def test_zero_disables_the_term_and_says_so(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_WAIT_BOUND_HEALTH_MIN_SHARE", "0")
        for _ in range(10):
            monitoring.record_wait_bound_attempt("rest")
            monitoring.record_wait_bound_breach_recent("rest")
        window = monitoring.wait_bound_breach_window()
        assert window["min_share"] == 0.0
        assert window["refusing"] is None, (
            "disabled is NOT DECIDED, never a silent True/False")


    def test_a_malformed_window_falls_back_to_the_default(self, monkeypatch):
        monkeypatch.setenv("TORTOISE_WAIT_BOUND_HEALTH_WINDOW_S", "not-a-number")
        assert (monitoring.wait_bound_health_window_s()
                == monitoring.WAIT_BOUND_HEALTH_WINDOW_S)

    def test_an_unknown_surface_is_refused(self):
        with pytest.raises(ValueError):
            monitoring.record_wait_bound_breach_recent("third-surface")


def test_share_never_exceeds_one():
    """A ratio of refused demand to demand cannot be 5.0 — and it is published.

    Measured (#12477 review round 10): five MCP seam breaches (which own their
    count off-HTTP) plus one served attempt gave `share=5.0`, which `/health`'s
    additive `refusals` block republishes; a dashboard rendering `share*100`
    printed 500%. The verdict is unaffected (it needs >= 0.5).
    """
    monitoring.reset_wait_bound_breach_window()
    for _ in range(5):
        monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_MCP)
    monitoring.record_wait_bound_attempt(monitoring.WAIT_BOUND_SURFACE_MCP)
    window = monitoring.wait_bound_breach_window()
    assert window["total"] == 5 and window["attempts"] == 1
    assert window["share"] == 1.0, (
        "all of the demand in this window was refused — never 5.0", window)


def test_a_raise_in_the_heartbeat_read_answers_503_instead_of_going_dark(monkeypatch):
    """The listener's contract is that it ALWAYS answers (#2850).

    Measured before this fix: `loop_heartbeat_info` raising produced NO HTTP
    RESPONSE AT ALL (`RemoteDisconnected: Remote end closed connection without
    response`) because that read sat outside the guard — the liveness signal going
    dark, which is the one outcome the class docstring says must never happen.
    """
    import socket

    def _boom(*_a, **_k):
        raise RuntimeError("heartbeat store unreadable")

    monkeypatch.setattr(monitoring, "loop_heartbeat_info", _boom)
    server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
    port = server.server_address[1]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks).decode("latin-1")
    assert raw.startswith("HTTP/1."), f"the listener went DARK instead of answering: {raw!r}"
    assert " 503 " in raw.split("\r\n", 1)[0], raw.split("\r\n", 1)[0]
    assert "verdict-unreadable" in raw
    # ⛔ AND THE DIAGNOSTICS SURVIVE THE VERY RAISE THAT DROPS THEM (#12477
    # review round 12). `info` used to start as `{}` and be filled only by the
    # call that raised, so the ONE response an operator needs the heartbeat
    # diagnostics on carried none of them — the opposite of the rule the degraded
    # arm states. Measured before: `loop_stale`/`loop_ticks` absent entirely.
    body = json.loads(raw.split("\r\n\r\n", 1)[1])
    for key in ("loop_age_ms", "loop_ticks", "loop_stale",
                "loop_lag_max_ms", "loop_lag_p99_ms", "loop_lag_samples"):
        assert key in body, (
            f"{key} is missing from the degraded arm — every diagnostic must be "
            "present and reported as UNMEASURED, never omitted")
        assert body[key] is None, (key, body[key])
    assert body["served"]["last_plane_serve_age_s"] is None, (
        "the degraded arm must carry the FULL served shape too")
    assert "registered" in body["dataplane"], (
        "the success arm publishes `dataplane.registered`; the degraded arm must "
        "carry the same key as UNMEASURED rather than omitting it (round 14)")


def test_an_unserialisable_reader_value_still_gets_an_ANSWER():
    """A payload this module does not own must not cost the whole response.

    `dataplane_verdict` puts the registered reader's WHOLE dict into `detail` when
    the state is unrecognised, and `_send` serialised without a fallback — so a
    value this module does not own made `json.dumps` raise inside `_send` and the
    listener answered NOTHING (`RemoteDisconnected`). Measured (#12477 review
    round 15): that is the DARK class round 10 fixed one field of, reintroduced
    one layer below it. `default=str` keeps the answer; a coerced value is a worse
    diagnostic and a far better answer than no response.
    """

    server = monitoring.start_health_listener(port=0, bind="127.0.0.1")
    monitoring.heartbeat_record()
    monitoring.set_dataplane_verdict_source(
        lambda: {"state": "OK", "detail": {"x": {1, 2, 3}}})  # a set: not JSON
    try:
        status, body = _http_get(server.server_address[1])
    finally:
        monitoring.set_dataplane_verdict_source(None)
        monitoring.stop_health_listener()
    assert status in (200, 503), body
    payload = json.loads(body)
    assert payload["dataplane"]["error"].startswith("unrecognised verdict state")
    assert "{1, 2, 3}" in str(payload["dataplane"]["detail"]), (
        "the value is COERCED, not dropped: the operator still sees what it was")


def test_loop_block_frames_keep_a_tortoise_caller_under_a_deep_client_stack(
        monkeypatch):
    """#13722: a deep stdlib/httpx stack must not drop the Tortoise caller."""
    import traceback

    stack = [
        traceback.FrameSummary("/app/tortoise/hosted_api.py", 29067,
                               "_capture_session_impl"),
        traceback.FrameSummary("/app/tortoise/hosted_api.py", 27904,
                               "capture_session"),
    ]
    stack += [
        traceback.FrameSummary(
            "/usr/lib/python3.12/site-packages/httpx/_client.py",
            900 + i, "_send_handling_auth")
        for i in range(20)
    ]
    stack.append(traceback.FrameSummary(
        "/usr/lib/python3.12/ssl.py", 1118, "read"))
    monkeypatch.setattr(monitoring.traceback, "extract_stack",
                        lambda _frames: stack)

    rendered = monitoring._format_frames(sys._getframe())
    assert len(rendered) == monitoring.LOOP_BLOCK_FRAME_LIMIT, rendered
    assert any("hosted_api.py" in frame and "capture_session" in frame
               for frame in rendered), rendered
    assert rendered[-1] == "ssl.py:1118 in read", rendered


def test_stopping_the_app_clears_every_registered_reader():
    """A registered reader must not outlive the app that registered it.

    Measured (#12477 review round 10): after boot+shutdown all three were still
    registered, so a later test in the same process that recorded a breach while
    the embedder lock was held had it silently DROPPED by the stale cold-start
    predicate — the "green by ordering luck" class again.
    """
    import asyncio

    from tortoise import hosted_api

    class _App:
        class state:
            pass

    app = _App()
    hosted_api.set_cold_start_source(lambda: True)
    hosted_api.set_dataplane_verdict_source(lambda: {"state": "healthy"})
    hosted_api.set_served_progress_source(lambda: {"last_served_age_s": 0.0})
    asyncio.run(hosted_api._stop_liveness(app))
    monitoring.record_wait_bound_attempt(monitoring.WAIT_BOUND_SURFACE_MCP)
    monitoring.record_wait_bound_breach(monitoring.WAIT_BOUND_SURFACE_MCP)
    window = monitoring.wait_bound_breach_window()
    assert window["total"] == 1, (
        "a stale cold-start predicate survived the app and dropped the breach", window)
