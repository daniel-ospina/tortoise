"""#13722 — `/health` must NAME why the box cannot answer, not only that it did not.

The issue measured `db.latency_ms` at **3 -> 241 -> 319 ms** on
`api.premiselabs.co` and could not adjudicate its own indicator 1 — connection
pool, instance saturation, or latency introduced by the 2026-11-17 migration —
because the serving process published **no CPU evidence at all**. The
re-measurement of 2026-12-04 made that the live question: the inflation was
present on a route that touches NO store (`/health` itself, 1.13 s against a
116-121 ms healthy floor), which is a host/capacity signature the surface could
not name.

The issue's own objective allows exactly this resolution — *"a store round trip
is back in single-digit milliseconds **or the reason it cannot be is named and
emitted**"* — so the behaviour under test is the naming:

1. a throttle that happened only in the LAST window is measured as a share and
   NAMED, while a first sample (no window yet) names nothing and reports
   ``null`` rather than a clean ``0``;
2. a box that is merely busy under pressure/load is named too, and an idle one
   is not (the naming is evidence-driven, not a constant);
3. on a host where a figure cannot be read at all, every affected value is
   ``null`` — never ``0``/``False``, which would read as a clean measurement —
   and the degraded arm carries the SAME key set as the success arm;
4. the cgroup QUOTA is what `effective_cpus` divides by, because `loadavg` is
   host-wide and `os.cpu_count()` is the host's count;
5. `GET /health` reports the block WITHOUT doing I/O (#2850: a liveness surface
   answers from memory) and without letting a capacity reading change `status`.

What is deliberately NOT asserted: the shape of a temporary file, the number of
statements, or the threshold constants as values. The constants are reporting
thresholds, so these tests drive them through their own named exports rather
than re-typing ``0.05``/``20.0``/``1.0`` here — a test that hard-codes the
threshold cannot tell "the threshold moved" from "the mechanism broke".
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path

import pytest

from tortoise import hosted_api, monitoring

_UNIFIED = "/tortoise.slice/app.slice/service"
_CPU_STAT_IDLE = """usage_usec 5000000
user_usec 3000000
system_usec 2000000
nr_periods 100
nr_throttled 0
throttled_usec 0
"""
_PROC_STAT = "cpu  100 0 100 1000 0 0 0 0 0 0\ncpu0 50 0 50 500 0 0 0 0 0 0\n"
_PSI_LINES = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n" \
             "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")


def _fixture_tree(root: Path, *, periods: int = 100, throttled: int = 0,
                  cpu_max: str | None = "max 100000",
                  cpu_pressure: str = _PSI_LINES,
                  write_cpu_stat: bool = True) -> dict:
    """A synthetic host: one cgroup with the files a cgroup-v2 box publishes.

    ⛔ THE LEAF `cpu.max` DEFAULTS TO `max 100000`, WHICH IS WHAT A REAL HOST PUBLISHES
    (kernel `Documentation/admin-guide/cgroup-v2.rst`: the file *"exists on non-root
    cgroups"* and *"the default is `max 100000`"*). A fixture whose leaf has NO
    `cpu.max` at all cannot tell an ancestor walk from a leaf read — the pre-fix code
    passed it too (#15886 review, P2).
    """
    cg = root / ("cgroup" + _UNIFIED)
    if write_cpu_stat:
        _write(cg / "cpu.stat",
               _CPU_STAT_IDLE.replace("nr_periods 100", f"nr_periods {periods}")
               .replace("nr_throttled 0", f"nr_throttled {throttled}"))
    if cpu_max is not None:
        _write(cg / "cpu.max", cpu_max)
    _write(cg / "cpu.pressure", cpu_pressure)
    _write(cg / "io.pressure", _PSI_LINES)
    _write(cg / "memory.pressure", _PSI_LINES)
    _write(root / "proc" / "self" / "cgroup", f"0::{_UNIFIED}\n")
    _write(root / "proc" / "stat", _PROC_STAT)
    _write(root / "proc" / "pressure" / "cpu.pressure", _PSI_LINES)
    return {
        "proc_cgroup": str(root / "proc" / "self" / "cgroup"),
        "cgroup_root": str(root / "cgroup"),
        "proc_stat": str(root / "proc" / "stat"),
        "pressure_root": str(root / "proc" / "pressure"),
    }


@pytest.fixture(autouse=True)
def _fresh_capacity():
    monitoring.reset_capacity()
    yield
    monitoring.reset_capacity()


def _set_cpu_stat(root: Path, *, periods: int, throttled: int) -> None:
    """Advance the synthetic host's cumulative throttling counters."""
    _write(root / ("cgroup" + _UNIFIED) / "cpu.stat",
           _CPU_STAT_IDLE.replace("nr_periods 100", f"nr_periods {periods}")
           .replace("nr_throttled 0", f"nr_throttled {throttled}"))


def _refresh(paths: dict) -> dict:
    return monitoring.refresh_capacity(**paths)


# ── 1: the window, and the naming that depends on it ──────────────────────


def test_a_throttled_window_is_measured_as_a_share_and_named(tmp_path):
    """One throttle AFTER the first sample is named; the first sample is `null`.

    The two samples are the whole point: `cpu.stat` is cumulative, so a share
    can only come from a DELTA. A first sample that reported ``0.0`` would be
    indistinguishable from a quiet box, which is the forever-red/forever-green
    pair the window exists to avoid.
    """
    paths = _fixture_tree(tmp_path, periods=100, throttled=0)
    first = _refresh(paths)
    assert first["throttle"]["window_share"] is None, (
        "the first sample has no window to divide by, so its share must be "
        "null — a 0 here reads as a measured clean window that never happened")
    assert "cgroup-throttled" not in first["reasons"]

    # The box spent a quarter of the next window's CFS periods off-CPU.
    _set_cpu_stat(tmp_path, periods=200, throttled=25)
    second = _refresh(paths)

    assert second["throttle"]["window_periods"] == 100
    assert second["throttle"]["window_throttled"] == 25
    assert second["throttle"]["window_share"] == 0.25
    assert second["throttle"]["periods"] == 200, (
        "the cumulative total rides along for context")
    assert "cgroup-throttled" in second["reasons"], (
        "a 25% quota-exhausted window is the kernel taking the CPU away, and "
        "the block must name it — this is the datum indicator 1 was missing")

    # …and a window that goes quiet CLEARS the name: it is a window, not a latch.
    _set_cpu_stat(tmp_path, periods=300, throttled=25)
    assert "cgroup-throttled" not in _refresh(paths)["reasons"]


# ── 2: the other mechanisms are named on their own evidence ────────────────


def test_pressure_and_load_name_a_busy_box_and_an_idle_one_is_not_named(
        tmp_path, monkeypatch):
    """PSI and load are separate mechanisms, so each names itself."""
    monkeypatch.setattr(monitoring.os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    idle = _refresh(_fixture_tree(tmp_path / "idle"))
    assert idle["reasons"] == [], (
        f"an idle box must name nothing; it named {idle['reasons']!r}")

    busy_pressure = (
        f"some avg10={monitoring.CAPACITY_PRESSURE_SOME_MIN + 25:.2f} "
        "avg60=30.00 avg300=10.00 total=1\n"
        "full avg10=5.00 avg60=3.00 avg300=1.00 total=1\n")
    monkeypatch.setattr(monitoring.os, "getloadavg",
                        lambda: (monitoring.CAPACITY_LOAD_PER_CPU_MIN * 99,
                                 monitoring.CAPACITY_LOAD_PER_CPU_MIN * 99,
                                 monitoring.CAPACITY_LOAD_PER_CPU_MIN * 99))
    busy = _refresh(_fixture_tree(tmp_path / "busy", cpu_pressure=busy_pressure))
    assert "cpu-pressure" in busy["reasons"]
    assert "load-above-cpus" in busy["reasons"]
    # ⛔ THE DECLARED CLOSED SET IS THE ONE PUBLISHED (#15886 review, P3): `CAPACITY_REASONS`
    # said "the closed set `reasons` draws from" while nothing read it, so the two could
    # drift with no red. Every published name must be a member.
    for block in (idle, busy):
        assert set(block["reasons"]) <= set(monitoring.CAPACITY_REASONS), block["reasons"]
    assert busy["pressure"]["cpu_some_avg10"] == \
        pytest.approx(monitoring.CAPACITY_PRESSURE_SOME_MIN + 25)


# ── 3: absence is not a clean measurement, and the arms are the same shape ──


def test_an_unreadable_host_reports_null_and_never_zero(tmp_path, monkeypatch):
    """No cgroup files: every figure is ``null``, and the names are not claimed.

    This is the host class that matters most for a false PASS — a box whose
    kernel does not publish the counters must not read as "no throttling".

    ⛔ THE LOAD IS INJECTED, like every other host read in this file. Leaving it to
    `os.getloadavg()` made this arm red for NO diff on a contended runner — the
    repo's own lane boxes run at load 15 on 8 CPUs — and it reds in the *honesty*
    arm, the most misleading place for a host-dependent false red (#15886 review, P2).
    """
    monkeypatch.setattr(monitoring.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    paths = _fixture_tree(tmp_path, write_cpu_stat=False, cpu_max=None)
    block = _refresh(paths)

    assert block["error"] is None, (
        "reading nothing is not a FAILURE — the block still carries what it "
        "could read, and the nulls are the statement")
    assert block["throttle"]["periods"] is None
    assert block["throttle"]["window_share"] is None
    assert block["steal"]["cumulative_pct"] == 0.0, (
        "/proc/stat was readable and its steal column really is 0 on an "
        "uncontended guest — the null rule is for UNREADABLE figures")
    assert block["reasons"] == []
    assert block["cpu_count"] and block["effective_cpus"], (
        "the CPU counts come from the process, not from cgroupfs")


def test_the_degraded_arm_carries_the_same_keys_as_the_success_arm(tmp_path):
    """A consumer must not bind to a key that exists only on one path."""
    good = _refresh(_fixture_tree(tmp_path))
    bad = monitoring.capacity_unavailable("boom")

    def shape(block):
        return {key: (sorted(value) if isinstance(value, dict) else None)
                for key, value in sorted(block.items())}

    assert shape(good) == shape(bad)
    assert bad["error"] == "boom"
    assert bad["throttle"]["window_share"] is None


# ── 4: the quota is what the load ratio divides by ─────────────────────────


def test_a_cgroup_quota_bounds_the_effective_cpu_count(tmp_path):
    """`loadavg` is host-wide; a 2-CPU quota on a 16-CPU host is 2 CPUs.

    Quota declared on an ANCESTOR of the process's own cgroup — the shape a
    `CPUQuota=` slice produces, and the one a reader that only looks at its own
    directory misses.
    """
    # The leaf carries the host default (`max 100000`) and the slice above holds the
    # quota — the shape a `CPUQuota=` unit actually produces.
    paths = _fixture_tree(tmp_path)
    _write(tmp_path / "cgroup" / "tortoise.slice" / "cpu.max", "200000 100000")
    block = _refresh(paths)

    assert block["quota_cpus"] == pytest.approx(2.0)
    assert block["effective_cpus"] == 2, (
        "a fractional/host-sized divisor would read the box as quiet while it "
        "is quota-starved")
    assert block["load"]["per_cpu"] == pytest.approx(
        block["load"]["one"] / 2, abs=0.01), (
        "the ratio must divide by the QUOTA, not by the host's cpu count")

    # A CHILD CAN TIGHTEN ITS ANCESTOR, NEVER EXCEED IT: two declared quotas bind at
    # the smaller. Keeping the first (or the deepest) would report the parent's 4.
    _write(tmp_path / ("cgroup" + _UNIFIED) / "cpu.max", "100000 100000")
    assert _refresh(paths)["quota_cpus"] == pytest.approx(1.0), (
        "the BINDING quota is the tightest one on the path")


# ── 5: the endpoint reports it, from memory, without deciding `status` ─────


def test_health_reports_capacity_without_sampling_and_without_folding_it_in(
        tmp_path, monkeypatch):
    """`/health` reads the cached block: no I/O (#2850), no `status` change."""
    paths = _fixture_tree(tmp_path, periods=100, throttled=0)
    _refresh(paths)
    _set_cpu_stat(tmp_path, periods=200, throttled=50)
    _refresh(paths)   # a second sample, so a window share exists
    cached = monitoring.capacity_snapshot()
    assert cached["throttle"]["window_share"] == 0.5

    def _no_io(*_args, **_kwargs):
        raise AssertionError(
            "/health sampled the host itself: the liveness surface must "
            "answer from memory (#2850)")

    # Any read the HANDLER does is a regression; the refresher already ran.
    monkeypatch.setattr(monitoring, "_capacity_text", _no_io)

    body = asyncio.run(hosted_api.health())
    assert body["capacity"]["throttle"]["window_share"] == 0.5
    assert "cgroup-throttled" in body["capacity"]["reasons"]

    # ⛔ The block is REPORTED. A starved box is still UP: folding it into
    # `status` would make Fly restart a healthy process forever (#10185).
    #
    # ⛔ THE TWO ARMS MUST DIFFER IN `reasons`, OR THIS PIN CANNOT SEE THE MOST
    # NATURAL REGRESSION (#15886 review, P3). Comparing two blocks that BOTH carry a
    # reason leaves a `status = "degraded" if reasons else status` fold green — the
    # verdict is identical in both arms. So the quiet arm is quiet (`reasons: []`)
    # and the loud one is not; only then does a presence-keyed fold move one of them.
    # ⛔ AND THE THREE TERMS ARE HELD HEALTHY, or the comparison cannot discriminate: on
    # a box with no live DB `status` is already "degraded", so a capacity fold would set
    # the SAME string and the assertion would pass over it. Forcing `db.ok`,
    # `backup_watcher.ok` and `record.ok` true makes "ok" the expected answer and any fold
    # a visible difference (#15886 review, P3 — measured: without this the mutant stays GREEN).
    monkeypatch.setattr(hosted_api._HEALTH_PROBE, "snapshot",
                        lambda: {"ok": True, "latency_ms": 0.5, "observed": True})
    monkeypatch.setattr(hosted_api, "_backup_watcher_health", lambda: {"ok": True})
    monkeypatch.setattr(hosted_api, "_record_health", lambda: {"ok": True})

    quiet = monitoring._capacity_empty_block()
    quiet["throttle"] = {**quiet["throttle"], "window_share": 0.0}
    monkeypatch.setattr(monitoring, "capacity_snapshot", lambda: quiet)
    calm = asyncio.run(hosted_api.health())
    assert calm["capacity"]["reasons"] == []
    assert calm["status"] == "ok", (
        "the fixture holds the three terms healthy, so the quiet arm must read ok — "
        "if it does not, this arm cannot tell a fold from the baseline")

    monkeypatch.setattr(monitoring, "capacity_snapshot", lambda: {
        **monitoring._capacity_empty_block(),
        "reasons": ["cgroup-throttled", "cpu-pressure"],
    })
    loud = asyncio.run(hosted_api.health())
    assert loud["capacity"]["reasons"], "the loud arm must be loud, or it proves nothing"
    assert loud["status"] == "ok", (
        "a capacity reading must not move `status`: a starved box is still UP, and folding "
        "it in makes Fly restart a healthy process forever (#10185)")


# ── 6: the on-loop refresher offloads the host sample off the event loop ──


def test_health_probe_loop_offloads_refresh_capacity_off_event_loop(
        tmp_path, monkeypatch):
    """#16474: `refresh_capacity()` must never sample the host on the loop.

    Four properties, one coarse test:

    1. ``_health_probe_loop`` with a blocked host read keeps the loop ticking
       (``asyncio.sleep(0.01)`` returns fast) and runs the read on the worker
       thread, publishing once it is released;
    2. two on-loop ``refresh_capacity()`` calls are single-flight;
    3. a worker thread that fails to START releases the gate for the next call;
    4. ``reset_capacity()`` mid-read invalidates the stale worker, so its late
       sample cannot overwrite the fresh state.
    """
    paths = _fixture_tree(tmp_path)
    real_capacity_raw = monitoring._capacity_raw

    def _wait_for_idle(timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with monitoring._CAPACITY_LOCK:
                if not monitoring._CAPACITY_REFRESH_IN_FLIGHT:
                    return True
            time.sleep(0.01)
        return False

    async def _on_loop_call():
        return monitoring.refresh_capacity(**paths)

    # ── 1: `_health_probe_loop` keeps the loop fast while the read is blocked ──
    import tortoise.hosted_api as ha_mod
    started = threading.Event()
    release = threading.Event()
    ran_on: list[tuple[str, bool]] = []

    def _blocked(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        ran_on.append((threading.current_thread().name, on_loop))
        started.set()
        release.wait(timeout=1.5)
        return real_capacity_raw(*args, **kwargs)

    monkeypatch.setattr(monitoring, "_capacity_raw", _blocked)

    async def _noop_probe(*_a, **_k):
        return None

    monkeypatch.setattr(ha_mod._HEALTH_PROBE, "run", _noop_probe)
    monkeypatch.setattr(ha_mod, "_health_probe_interval", lambda: 0.01)

    async def _drive():
        t0 = time.perf_counter()
        task = asyncio.create_task(ha_mod._health_probe_loop())
        try:
            deadline = time.perf_counter() + 2.0
            while not started.is_set() and time.perf_counter() < deadline:
                await asyncio.sleep(0.005)
            assert started.is_set(), \
                "the capacity worker never reached the blocked host read"
            await asyncio.sleep(0.01)
            elapsed = time.perf_counter() - t0
        finally:
            release.set()  # free the worker so it can publish
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return elapsed

    elapsed = asyncio.run(_drive())

    assert elapsed < 0.2, (
        f"the event loop stalled {elapsed:.3f}s while the capacity read was "
        f"blocked — the sample is still running on the event loop (#16474)")
    assert ran_on and ran_on[0][1] is False, (
        f"`_capacity_raw` ran ON the event loop (thread={ran_on[0][0]!r}) — "
        f"the sample must run on the worker thread, never the loop (#16474)")
    assert ran_on[0][0] == "tortoise-capacity-refresh", (
        f"the worker thread is named {ran_on[0][0]!r}, not "
        f"'tortoise-capacity-refresh'")
    assert _wait_for_idle(), "the capacity worker never finished"
    assert monitoring._CAPACITY_BLOCK is not None, (
        "the off-loaded sample never reached the published block — the worker "
        "ran `_capacity_raw` off-loop but its result was never published "
        "(#16474)")

    # ── 2: two on-loop calls are single-flight ──
    monitoring.reset_capacity()
    started = threading.Event()
    release = threading.Event()
    entered: list[str] = []

    def _blocked_once(*args, **kwargs):
        entered.append(threading.current_thread().name)
        started.set()
        release.wait(timeout=10.0)
        return real_capacity_raw(*args, **kwargs)

    monkeypatch.setattr(monitoring, "_capacity_raw", _blocked_once)

    async def _double():
        monitoring.refresh_capacity(**paths)
        await asyncio.sleep(0)
        monitoring.refresh_capacity(**paths)

    asyncio.run(_double())
    assert started.wait(5.0), "the first worker never reached the host read"
    assert len(entered) == 1, (
        f"two on-loop `refresh_capacity()` calls spawned {len(entered)} "
        f"worker(s) — single-flight must hand the read to ONE thread (#16474)")
    release.set()
    assert _wait_for_idle(), "the single worker never finished"

    # ── 3: a worker that cannot start releases the gate ──
    monitoring.reset_capacity()
    monkeypatch.setattr(monitoring, "_capacity_raw", real_capacity_raw)
    real_start = threading.Thread.start
    failed = {"done": False}

    def _flaky_start(self):
        if not failed["done"] and self.name == "tortoise-capacity-refresh":
            failed["done"] = True
            raise RuntimeError("simulated thread start failure")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", _flaky_start)

    asyncio.run(_on_loop_call())  # start fails; the gate must be released
    with monitoring._CAPACITY_LOCK:
        assert monitoring._CAPACITY_REFRESH_IN_FLIGHT is False, (
            "a worker that failed to START left the single-flight gate held — "
            "the next caller would serve the cached block forever (#16474)")
        assert monitoring._CAPACITY_REFRESH_THREAD is None
    asyncio.run(_on_loop_call())  # the retry now starts a real worker
    assert _wait_for_idle(), "the retried worker never finished"
    assert monitoring.capacity_snapshot()["throttle"]["periods"] == 100, (
        "the retried worker never published its sample")

    # ── 4: reset_capacity mid-read blocks the stale overwrite ──
    monitoring.reset_capacity()
    started = threading.Event()
    release = threading.Event()

    def _blocked_stale(*args, **kwargs):
        started.set()
        release.wait(timeout=10.0)
        return real_capacity_raw(*args, **kwargs)

    monkeypatch.setattr(monitoring, "_capacity_raw", _blocked_stale)

    asyncio.run(_on_loop_call())  # worker blocks inside the host read
    assert started.wait(5.0), "the stale worker never reached the host read"
    with monitoring._CAPACITY_LOCK:
        stale_thread = monitoring._CAPACITY_REFRESH_THREAD
    monitoring.reset_capacity()  # mid-read: bump gen, clear the block
    assert monitoring.capacity_snapshot()["error"] == "not sampled yet"
    release.set()
    if stale_thread is not None:
        stale_thread.join(timeout=5.0)
        assert not stale_thread.is_alive(), "the stale worker never drained"
    assert monitoring.capacity_snapshot()["error"] == "not sampled yet", (
        "a stale worker's late sample overwrote the state reset mid-read — "
        "the generation guard must discard it (#16474)")
