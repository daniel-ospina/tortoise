"""#17817 Slice 1 — bounded rejection execution, AT2 physical permits, detail-GET
bound, checkpoint timeout separation, and bounded recovery slices.

Every test here grades the BEHAVIOUR the Slice 1 plan names (Tasks 2–7):

* **AT2** — the logical admission slot (`_CAPTURE_IN_FLIGHT`) and a PHYSICAL
  execution permit are separate accountings. The watchdog may reclaim the
  logical slot; only the worker's own return releases the physical permit, and
  `/health` publishes both (`physical_workers_active`).
* **AT3 / Outcome B** — the rejection tail (stored-harness lookup, last-error
  persistence, cohort-cost incident) runs on a dedicated bounded lane, never the
  `asyncio.run()` default executor (Python 3.12's `shutdown_default_executor()`
  joins it, so one slow lookup delayed the synchronous MCP return), under a
  bound, with the rejection clock started at the original refusal site.
* **Task 6** — the detail-GET's Record-turn read is bounded by the standard
  record-read budget (it used to be ~81 s), and the checkpoint's Record bounds
  stay separate from the live writer's 2.5 s lock / 5 s statement limits.
* **Task 7 / AT4** — recovery is a bounded slice with hard per-slice caps and a
  restart-persistent cursor; the index read and the drain's presence check are
  bounded DB queries (`LIMIT`, `SELECT 1 ... LIMIT 1`); a mapping learned from
  authoritative metadata resolves legacy bodies (no graph id) across slices and
  restarts without a control-plane lookup; the cadence is `<= 6 s` while a
  backlog remains and healthy, and stays at the caller's interval under host
  pressure.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tortoise import capture_intake as ci
from tortoise import extraction_checkpoint as ec
from tortoise import hosted_api as ha
from tortoise import record_writer as rw


# ─────────────────────────────────────────────────────────────────────────────
# AT2 — physical execution permits
# ─────────────────────────────────────────────────────────────────────────────
def test_capture_health_publishes_physical_workers_active_on_both_arms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`physical_workers_active` is published beside `in_flight`, on both arms.

    The degraded arm must carry the SAME key set — a key that exists only on the
    healthy path is how a dashboard consumer binds to a field that vanishes in
    exactly the failure it was meant to explain (`#12992 review P2`).
    """
    healthy = ha._capture_health()
    assert "physical_workers_active" in healthy
    assert healthy["error"] is None

    class _BrokenExecutor:
        # Inside the try block `_CAPTURE_EXECUTOR._max_workers` is read; removing
        # it drives the degraded arm deterministically.
        pass

    monkeypatch.setattr(ha, "_CAPTURE_EXECUTOR", _BrokenExecutor())
    degraded = ha._capture_health()
    assert degraded["error"] is not None
    assert set(degraded) == set(healthy)
    assert degraded["physical_workers_active"] is None


def test_watchdog_releases_logical_slot_but_not_the_physical_permit() -> None:
    """A reclaimed slot must not pretend its pool thread is free (AT2).

    Simulates the exact transition the plan separates: a worker is STILL running
    when the watchdog calls `slot.worker_done()`. The logical capacity goes back
    (another request may be admitted) while the PHYSICAL permit stays held until
    the callable returns — and returns to zero when it does.
    """
    assert ha._capture_physical_active_count() == 0

    class _FakeSlot:
        def __init__(self) -> None:
            self.worker_done_calls = 0

        def mark_worker_bound(self) -> None:
            pass

        def reserve_hold(self) -> None:
            pass

        def release_hold(self) -> None:
            pass

        def worker_done(self) -> None:
            self.worker_done_calls += 1

    slot = _FakeSlot()
    guard = ha._CaptureDispatchGuard(slot)
    started = threading.Event()
    release = threading.Event()

    def _work() -> str:
        started.set()
        release.wait(5.0)
        return "done"

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        cfut = ha._submit_off_loop(pool, guard, _work, (), {})
        guard.release(armed=True)
        assert started.wait(5.0), "the dispatched worker never started"
        assert ha._capture_physical_active_count() == 1

        # The watchdog: reclaims the LOGICAL slot while the worker still runs.
        slot.worker_done()
        assert slot.worker_done_calls == 1
        assert ha._capture_physical_active_count() == 1, (
            "the watchdog decremented the PHYSICAL permit — a still-running "
            "pool thread must remain counted (AT2)"
        )

        release.set()
        assert cfut.result(timeout=5.0) == "done"
        assert ha._capture_physical_active_count() == 0
    finally:
        release.set()
        pool.shutdown(wait=True)


def test_refused_submission_never_takes_a_physical_permit() -> None:
    """An executor refusal exits before the callable runs — no permit held."""
    assert ha._capture_physical_active_count() == 0

    class _Slot:
        def __init__(self) -> None:
            self.worker_done_calls = 0

        def mark_worker_bound(self) -> None:  # pragma: no cover - not reached
            raise AssertionError("a refused submission must not bind the slot")

        def reserve_hold(self) -> None:  # pragma: no cover - not reached
            raise AssertionError("a refused submission must not reserve a hold")

        def release_hold(self) -> None:  # pragma: no cover - not reached
            raise AssertionError("a refused submission must not release a hold")

        def worker_done(self) -> None:
            self.worker_done_calls += 1

    slot = _Slot()
    guard = ha._CaptureDispatchGuard(slot)
    guard.release(armed=False)

    def _never() -> str:  # pragma: no cover - the gate refuses before running
        raise AssertionError("the extractor ran from a REFUSED submission")

    assert guard(_never, (), {}) is None
    assert slot.worker_done_calls == 1
    assert ha._capture_physical_active_count() == 0


# ─────────────────────────────────────────────────────────────────────────────
# AT3 / Outcome B — the rejection lane is bounded and off the default executor
# ─────────────────────────────────────────────────────────────────────────────
def test_stored_harness_lookup_is_bounded_and_off_the_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 400 ms lookup must not delay a refusal past its ~100 ms lookup bound.

    And it must not run on `asyncio.to_thread`'s default executor, which
    `asyncio.run()` teardown JOINS — that is the mechanism by which a slow
    lookup delayed the synchronous MCP tool return by its whole duration
    (AT6 (ii), Outcome B).

    The elapsed time is measured the way the plan grades it: around
    `asyncio.run(...)`, INCLUDING loop teardown.
    """
    gate = threading.Event()

    def _slow_lookup(org, session_id):
        gate.wait(2.0)  # the injected 400 ms+ stall
        return "pi"

    monkeypatch.setattr(ha, "_read_stored_session_harness", _slow_lookup)

    def _no_default_executor(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError(
            "the refusal path used asyncio.to_thread — the shared default "
            "executor that asyncio.run() teardown joins (AT3)"
        )

    monkeypatch.setattr(ha.asyncio, "to_thread", _no_default_executor)

    started = time.monotonic()
    try:
        result = asyncio.run(ha._stored_session_harness({"org_id": "o"}, "sid"))
        elapsed = time.monotonic() - started
    finally:
        gate.set()

    assert result is ha._CAPTURE_HARNESS_UNAVAILABLE, (
        "a lookup that misses the bound must report UNAVAILABLE — not the "
        "same None a confirmed absent harness returns, or the error would be "
        "attributed to the caller's claim"
    )
    assert elapsed < ha._CAPTURE_REFUSAL_LOOKUP_BOUND_S + 0.35, elapsed
    assert elapsed < 0.5, (
        f"the bounded lookup + asyncio.run teardown took {elapsed:.3f}s — the "
        "default executor was joined again"
    )


def test_last_error_offload_is_bounded_and_still_durable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing the bookkeeping bound releases the REFUSAL, never drops the write."""
    landed: list[tuple] = []
    gate = threading.Event()

    def _slow_write(org_id, harness, detail):
        gate.wait(3.0)
        landed.append((org_id, harness, detail))

    monkeypatch.setattr(ha, "_record_capture_last_error", _slow_write)

    async def _run() -> float:
        t0 = time.monotonic()
        await ha._record_capture_last_error_off_loop("org-1", "pi", "detail")
        return time.monotonic() - t0

    try:
        elapsed = asyncio.run(_run())
        assert elapsed < ha._CAPTURE_REFUSAL_BOOKKEEPING_BOUND_S + 0.2, elapsed
        gate.set()
        deadline = time.monotonic() + 3.0
        while not landed and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        gate.set()
    assert landed == [("org-1", "pi", "detail")], (
        "the abandoned await dropped the last-error write — the refusal is "
        "bounded, the bookkeeping stays durable"
    )


def test_sync_bounded_last_error_returns_within_the_bookkeeping_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The MCP (sync) twin is bounded too — it just cannot 'abandon an await'."""
    gate = threading.Event()

    monkeypatch.setattr(ha, "_record_capture_last_error", lambda *a, **k: gate.wait(3.0))

    started = time.monotonic()
    try:
        ok = ha._record_capture_last_error_sync_bounded("org-1", "pi", "detail")
        elapsed = time.monotonic() - started
    finally:
        gate.set()
    assert ok is False
    assert elapsed < ha._CAPTURE_REFUSAL_BOOKKEEPING_BOUND_S + 0.2, elapsed


def test_bookkeeping_bound_shrinks_to_the_refusal_deadline() -> None:
    """One absolute 500 ms deadline shared by every step of the tail.

    Two independent 250 ms waits (incident + last error) used to add up to a
    600 ms refusal-to-log; with a stamped clock each step takes the smaller of
    its own bound and what is LEFT.
    """
    assert ha._bounded_by_deadline(0.25, None) == 0.25

    fresh: dict = {}
    ha._stamp_capture_refusal_clock(fresh, RuntimeError("x"))
    assert fresh["capture_refusal_deadline"] == (
        fresh["capture_refusal_t0"] + ha._CAPTURE_REFUSAL_DEADLINE_S
    )

    # A tail that already spent 400 ms leaves 100 ms (not another 250).
    spent = {"capture_refusal_deadline": time.monotonic() - 0.4 + 0.5}
    remaining = ha._capture_refusal_remaining(spent)
    assert remaining is not None and 0.05 < remaining < 0.15, remaining
    assert ha._bounded_by_deadline(0.25, spent) < 0.15

    # Past the deadline: nothing is waited for (the work still runs).
    expired = {"capture_refusal_deadline": time.monotonic() - 1.0}
    assert ha._bounded_by_deadline(0.25, expired) == 0.0


def test_abandoned_error_write_cannot_revive_a_cleared_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed refusal write must not land after a later success cleared it."""
    gate = threading.Event()
    landed: list[tuple] = []

    def _write(org_id, harness, detail):
        if detail is not None:
            gate.wait(3.0)
        landed.append((org_id, harness, detail))

    monkeypatch.setattr(ha, "_record_capture_last_error", _write)

    # The clear is driven through the PRODUCTION clear path
    # (`_record_capture_error_outcome`, #17742) — not a refusal wrapper with
    # `detail=None`, a shape no production caller produces. The old test
    # exercised the fence against itself and missed that the production clear
    # never took a generation in the shared intent map (#17882 review P2).
    key = ha._capture_last_error_key("pi")
    assert key
    persisted: dict = {key: "boom (ref: ref1)"}

    async def _fake_cas(org_id, mutate, *, describe):
        return mutate(persisted)

    monkeypatch.setattr(ha, "_mutate_jsonb_state_cas_off_loop", _fake_cas)

    async def _run() -> None:
        # The refusal's write is abandoned at its bound ...
        await ha._record_capture_last_error_off_loop("org-1", "pi", "boom")
        # ... a newer success CLEARS the same key ...
        await ha._record_capture_error_outcome(
            {"org_id": "org-1"}, "sess-1", "pi", None, recovery=True,
            legacy_error_ref="ref1")
        assert persisted[key] is None, "the success clear did not apply"
        # ... and only then does the abandoned worker finish.
        gate.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            with ha._CAPTURE_LAST_ERROR_INTENT_LOCK:
                written = [g for g in ha._CAPTURE_LAST_ERROR_INTENT.values()]
            if written and max(g for g, _ in written) == 2:
                await asyncio.sleep(0.1)
                break

    try:
        asyncio.run(_run())
    finally:
        gate.set()
    assert landed, "the bookkeeping write never ran"
    assert landed[-1] == ("org-1", "pi", None), (
        f"a delayed refusal write restored a failure after the success clear: {landed!r}"
    )
    assert ("org-1", "pi", None) in landed


def test_rejection_clock_starts_at_the_original_refusal_site() -> None:
    """The clock is stamped where the refusal was RAISED, and is setdefault.

    The decorator wraps the REAL `_capture_session_impl` (a rename-plus-wrapper
    broke three contract pins that resolve that function's source/AST), so this
    drives the decorator over a refusing inner function with the same shape.
    """

    @ha._capture_refusal_clock
    async def _refusing_capture(body, request, org, slot, state=None, _graph_ops=None):
        raise ha.HTTPException(status_code=409, detail={"code": "c"})

    state: dict = {}

    async def _run():
        with pytest.raises(ha.HTTPException):
            await _refusing_capture(None, None, {}, None, state=state)

    asyncio.run(_run())
    assert "capture_refusal_t0" in state
    assert state["capture_refusal_status"] == 409
    first = state["capture_refusal_t0"]

    # A second (outer) forwarding of the same refusal must NOT reset the clock.
    ha._stamp_capture_refusal_clock(state, ha.HTTPException(409, "again"))
    assert state["capture_refusal_t0"] == first
    assert ha._capture_refusal_elapsed_ms(state) >= 0.0
    assert ha._capture_refusal_elapsed_ms(None) is None


def test_cohort_cost_incident_and_gate_ride_their_own_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cohort incident/gate are off `asyncio.to_thread` and off each other.

    The incident is filed on the bounded refusal lane; the gate (an UNBOUNDED
    await on every fresh capture) runs on its own lane so an abandoned refusal
    bound can never park every later capture's gate (review P1).
    """
    filed: list[str] = []
    gated: list[str] = []

    monkeypatch.setattr(
        "tortoise.cohort_cost.file_cohort_cost_incident",
        lambda org_id, detail: filed.append(org_id) or True,
    )
    monkeypatch.setattr(
        "tortoise.cohort_cost.enforce_cohort_cost_cap",
        lambda org: gated.append(org["org_id"]) or None,
    )

    def _no_default_executor(*args, **kwargs):  # pragma: no cover
        raise AssertionError(
            "the cohort path ran on asyncio.to_thread — the loop's shared "
            "default executor joined by asyncio.run() teardown (AT3)"
        )

    monkeypatch.setattr(ha.asyncio, "to_thread", _no_default_executor)

    assert asyncio.run(ha._capture_file_cohort_cost_incident("org-x", {"cap": 1})) is True
    asyncio.run(ha._capture_enforce_cohort_cost_cap({"org_id": "org-x"}))

    assert filed == ["org-x"]
    assert gated == ["org-x"]
    assert ha._CAPTURE_GATE_EXECUTOR is not ha._CAPTURE_REFUSAL_EXECUTOR


# ─────────────────────────────────────────────────────────────────────────────
# Task 6 — detail-GET turn-read bound and checkpoint/live timeout separation
# ─────────────────────────────────────────────────────────────────────────────
def test_detail_get_turn_read_is_bounded_by_the_record_read_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It used to be ~81 s (connect + 5 x 15 s statements); it is the read budget."""
    from tortoise import monitoring

    bound = ha._session_record_read_timeout()
    assert bound == monitoring.record_read_timeout_s()
    assert bound < 10.0, "the detail-GET turn read must fit inside the 10 s bound"

    # Resolved at CALL time, so a test (or operator) can shrink it.
    monkeypatch.setattr(monitoring, "record_read_timeout_s", lambda: 2.5)
    assert ha._session_record_read_timeout() == 2.5


def test_checkpoint_record_bounds_are_separate_from_the_live_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither bound may override the other (#17817, Task 6).

    * checkpoint: `open_record`'s 15 s statement ceiling, and `lock_timeout = 0`
      armed TRANSACTION-LOCALLY on the same transaction as its statement;
    * live writer: 2.5 s lock / 5 s statement.
    """
    # The checkpoint's statement bound is its OWN — not the live writer's.
    assert ec.CHECKPOINT_STATEMENT_TIMEOUT_MS != rw.LIVE_WRITE_STATEMENT_TIMEOUT_MS

    calls: list[dict] = []
    statements: list[tuple] = []

    class _Cursor:
        def execute(self, sql, args):
            self.sql = sql
            statements.append((sql, args))

        def fetchall(self):
            return [(None,)]

        def fetchone(self):
            return None

        def close(self):
            pass

    class _Conn:
        def commit(self):
            pass

        def close(self):
            pass

    def _spy_open_record(dsn=None, statement_timeout_ms=None, **kwargs):
        calls.append({"dsn": dsn, "statement_timeout_ms": statement_timeout_ms})
        return _Conn()

    monkeypatch.setattr("tortoise.record_serve.open_record", _spy_open_record)
    monkeypatch.setattr(
        "tortoise.record_projection.scope_connection", lambda conn, org_id: _Cursor()
    )

    store = ec.Store.__new__(ec.Store)
    store.dsn = "postgresql://example/db"
    store.key = ("org", "graph", "sid")
    store.execute("SELECT 1", ())

    assert calls == [
        {
            "dsn": "postgresql://example/db",
            "statement_timeout_ms": ec.CHECKPOINT_STATEMENT_TIMEOUT_MS,
        }
    ]
    # The checkpoint's own lock bound is ENFORCED before its statement (a
    # role/pooler default `lock_timeout` would otherwise abort a lease
    # statement on a lock and drop the receipt for work that did land).
    assert statements[0][0] == "SELECT set_config('lock_timeout', %s, true)"
    assert statements[0][1] == ("0",), "the checkpoint's lock_timeout is not 0"
    assert statements[-1][0] == "SELECT 1"


def test_checkpoint_opens_four_concurrent_captures_without_queueing() -> None:
    """The open lane must not serialize concurrent captures behind a narrow pool."""
    gate = threading.Event()

    def _open():
        gate.wait(2.0)

    try:
        futures = [ec._OPEN_EXECUTOR.submit(_open) for _ in range(4)]
        # All four are RUNNING concurrently: each started before the gate opens.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            running = sum(1 for f in futures if f.running())
            if running == 4:
                break
            time.sleep(0.02)
        assert running == 4, (
            f"only {running} of 4 checkpoint opens ran concurrently — the lane "
            "is too narrow for the capture pool it fronts"
        )
    finally:
        gate.set()
        for f in futures:
            f.result(timeout=5.0)


# ─────────────────────────────────────────────────────────────────────────────
# Task 7 / AT4 — bounded recovery slices, cursor, DB bounds, cadence, tenancy
# ─────────────────────────────────────────────────────────────────────────────
def _stage(tmp_path: Path, n: int, *, body_extra: int = 0) -> list[Path]:
    root = tmp_path / "stage"
    root.mkdir()
    paths: list[Path] = []
    base = 1_800_000_000.0
    for i in range(n):
        item_id = f"item-{i:04d}"
        path, _sha = ci.stage_body(
            str(root),
            item_id=item_id,
            org_id="org-1",
            graph="g",
            session_id=f"s-{i}",
            enqueued_at=base + i,
            payload={"turns": ["x" * body_extra]},
            graph_id="gid-1",
        )
        paths.append(Path(path))
    return paths


def test_recovery_slice_caps_scan_and_resumes_from_the_cursor(
    tmp_path: Path,
) -> None:
    """Three bodies, `max_scan=2`: two slices enrol all three, cursor clears."""
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    rows: list[dict] = []

    cursor: dict = {}
    now = 1_800_010_000.0
    first = ci.enrol_staged_bodies(root, rows.append, now=now, grace_s=0, cursor=cursor, max_scan=2)
    assert len(first) == 2
    assert cursor["truncated"] is True
    assert cursor["after"] is not None

    second = ci.enrol_staged_bodies(
        root, rows.append, now=now, grace_s=0, cursor=cursor, max_scan=2
    )
    assert len(second) == 1
    assert cursor["truncated"] is False
    assert "after" not in cursor, (
        "a slice that reached the end of the listing must clear the cursor"
    )

    assert {r["item_id"] for r in rows} == {"item-0000", "item-0001", "item-0002"}
    assert all(Path(r["staged_path"]).exists() for r in rows)


def test_recovery_hash_budget_bounds_bodies_hashed_per_slice(
    tmp_path: Path,
) -> None:
    """A hash budget splits the slice; the next slice makes forward progress."""
    _stage(tmp_path, 3, body_extra=4096)
    root = str(tmp_path / "stage")
    rows: list[dict] = []
    cursor: dict = {}
    now = 1_800_010_000.0

    first = ci.enrol_staged_bodies(
        root, rows.append, now=now, grace_s=0, cursor=cursor, max_hash_bytes=4096 + 512
    )
    assert len(first) == 1, "the hash budget did not bound the slice"
    assert cursor["truncated"] is True

    rest = ci.enrol_staged_bodies(root, rows.append, now=now, grace_s=0, cursor=cursor)
    assert len(rest) == 2
    assert len({r["item_id"] for r in rows}) == 3


def test_recovery_rejects_a_header_that_exceeds_the_header_cap(
    tmp_path: Path,
) -> None:
    """`max_header = 64 KiB/file` — a payload-shaped first line is unreadable."""
    bogus = tmp_path / "bogus.body"
    bogus.write_text("x" * (ci.CAPTURE_RECOVERY_MAX_HEADER_BYTES + 64), encoding="utf-8")
    with pytest.raises(ci.StagedBodyUnavailable):
        ci.read_staged_meta(str(bogus))


def test_bounded_id_index_resolves_truncated_membership_through_the_probe() -> None:
    """A truncated prefetch must not read as 'not indexed'."""
    index = ci.BoundedIdIndex({"a"}, lambda i: i == "b", truncated=True)
    assert "a" in index
    assert "b" in index  # answered by the bounded per-id probe
    assert "c" not in index

    unprobed = ci.BoundedIdIndex({"a"}, lambda i: i == "b", truncated=False)
    assert "b" not in unprobed, "an untruncated prefetch is authoritative"


def test_has_rows_asks_a_bounded_presence_probe() -> None:
    """`has_rows()` is `SELECT 1 LIMIT 1`, never a full id-set materialization."""
    calls: list[str] = []

    class _Store:
        def item_ids(self, limit=None):  # pragma: no cover - must not be used
            raise AssertionError("has_rows materialized the id set instead of probing (AT4)")

        def has_any_row(self):
            calls.append("has_any_row")
            return True

    queue = ci.CaptureIntake(store=_Store())
    assert queue.has_rows() is True
    assert calls == ["has_any_row"]


def test_record_store_queries_are_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`item_ids(limit=)`, `has_item`, `has_any_row` carry their LIMIT clauses."""
    seen: list[tuple[str, tuple]] = []

    class _Cursor:
        def execute(self, sql, params):
            seen.append((sql, tuple(params)))

        def fetchall(self):
            return [("item-1",)]

        def fetchone(self):
            return (1,)

        def close(self):
            pass

    class _Conn:
        def cursor(self):
            return _Cursor()

        def commit(self):
            pass

        def close(self):
            pass

    store = ci.RecordIntakeStore(
        "org-1", "graph-1", connection=_Conn(), scope_fn=lambda conn, org_id: conn.cursor()
    )

    assert store.item_ids(limit=7) == {"item-1"}
    sql, params = seen[-1]
    assert "LIMIT %s" in sql and params == ("org-1", "graph-1", 7)

    assert store.has_item("item-1") is True
    sql, params = seen[-1]
    assert sql.endswith("LIMIT 1") and params == ("org-1", "graph-1", "item-1")

    assert store.has_any_row() is True
    sql, params = seen[-1]
    assert "SELECT 1 FROM public.capture_intake" in sql
    assert sql.endswith("LIMIT 1") and params == ("org-1", "graph-1")


def test_recovery_cadence_is_under_six_seconds_only_with_a_healthy_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`<= 6 s` start-to-start while healthy with a backlog; `interval` else."""
    monkeypatch.setattr(ha, "_CAPTURE_RECOVERY_SLICE_BACKLOG", True)
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)
    assert ha._capture_recovery_next_delay(60.0) <= 6.0

    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: True)
    assert ha._capture_recovery_next_delay(60.0) == 60.0, (
        "host-pressure backoff must keep the 60 s interval"
    )

    monkeypatch.setattr(ha, "_CAPTURE_RECOVERY_SLICE_BACKLOG", False)
    monkeypatch.setattr(ha, "_capture_intake_host_overloaded", lambda: False)
    assert ha._capture_recovery_next_delay(60.0) == 60.0


def test_learned_tenancy_resolves_a_legacy_body_without_the_control_plane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A graph id learned from authoritative metadata persists across slices.

    This is the cross-slice `#14712` legacy resolution (`#688` Issue #5): a
    legacy body carries `org_id` + graph NAME only, so during a control-plane
    outage it used to be skipped on every pass forever.
    """
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(tmp_path))
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: False)

    # Nothing learned yet: a legacy body resolves to nothing.
    assert ha._capture_intake_legacy_graph_ids("org-1", "ns-a") == {}

    # A newer body for the same tenant carries the authoritative ids: a custom
    # graph (name + id) and an org-wide body (default namespace + default id).
    ha._capture_recovery_learn_tenancy("org-1", {"graph_id": "gid-a", "graph_namespace": "ns-a"})
    ha._capture_recovery_learn_tenancy(
        "org-1", {"default_graph_id": "gid-d", "graph_namespace": "ns-d"}
    )

    # A legacy body resolves from the LEARNED map with the control plane off.
    assert ha._capture_intake_legacy_graph_ids("org-1", "ns-a") == {"graph_id": "gid-a"}
    # The org-wide envelope named `ns-d` as the default namespace and `gid-d`
    # as its graph id — both resolve to that ONE graph, consistently.
    assert ha._capture_intake_legacy_graph_ids("org-1", "ns-d") == {"graph_id": "gid-d"}
    assert ha._capture_intake_legacy_graph_ids("org-1", None) == {
        "default_graph_id": "gid-d",
        "graph_namespace": "ns-d",
    }
    # A different graph name gets nothing rather than the wrong tenant.
    assert ha._capture_intake_legacy_graph_ids("org-1", "ns-b") == {}


def test_learned_tenancy_is_namespace_keyed_so_graphs_cannot_cross_bind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later org-wide body must not clobber a custom graph's learned id."""
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(tmp_path))
    ha._capture_recovery_learn_tenancy("org-1", {"graph_id": "gid-a", "graph_namespace": "ns-a"})
    ha._capture_recovery_learn_tenancy(
        "org-1", {"default_graph_id": "gid-d", "graph_namespace": "ns-d"}
    )

    learned = ha._capture_recovery_learned_tenancy("org-1")
    # The default namespace maps to the default id too, so a NAMED legacy body
    # for it and an UNNAMED one resolve to the same graph.
    assert learned["namespaces"] == {"ns-a": "gid-a", "ns-d": "gid-d"}
    assert learned["default_graph_id"] == "gid-d"
    assert learned["default_namespace"] == "ns-d"
    assert ha._resolve_learned_tenancy(learned, "ns-a") == {"graph_id": "gid-a"}
    assert ha._resolve_learned_tenancy(learned, "ns-d") == {"graph_id": "gid-d"}


def test_learned_tenancy_is_persisted_across_a_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mapping lives under the stage root, so a new process reads it."""
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(tmp_path))
    ha._capture_recovery_learn_tenancy("org-1", {"graph_id": "gid-a", "graph_namespace": "ns-a"})

    on_disk = json.loads((tmp_path / ha._CAPTURE_RECOVERY_TENANCY_FILE).read_text())
    assert on_disk["org-1"]["namespaces"] == {"ns-a": "gid-a"}

    # A fresh read (as a restarted process would do) sees the same mapping.
    assert ha._capture_recovery_learned_tenancy("org-1") == {"namespaces": {"ns-a": "gid-a"}}


def test_recovery_slice_defers_bodies_when_the_index_is_unreadable(
    tmp_path: Path,
) -> None:
    """An unreadable tenant index settles NOTHING and remembers NOTHING.

    The stage listing is the single source of truth (review P1): the blocked
    bodies stay on disk, the cursor clears at the end of the listing, and the
    next pass re-walks from the oldest body and retries them. There is no
    persisted deferred list to overflow or lose an entry from.
    """
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    rows: list[dict] = []
    cursor: dict = {}

    out = ci.enrol_staged_bodies(
        root,
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: None,
    )

    assert out == []
    assert "deferred" not in cursor
    assert cursor.get("after") is None, (
        "the cursor must wrap at the end of the listing so the blocked bodies "
        "are retried from the head on the next pass"
    )
    assert cursor["truncated"] is True
    # Next pass with the index readable settles every blocked body.
    out2 = ci.enrol_staged_bodies(
        root, rows.append, now=1_800_010_000.0, grace_s=0,
        cursor=cursor, existing_ids=lambda org_id, graph: set())
    assert sorted(m["item_id"] for m in out2) == [
        "item-0000", "item-0001", "item-0002"]
    assert cursor["truncated"] is False
    assert "deferred" not in cursor



def test_recovery_slice_makes_progress_even_under_an_expired_wall_budget(
    tmp_path: Path,
) -> None:
    """The first entry always settles, so a slice can never livelock."""
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    rows: list[dict] = []
    cursor: dict = {}

    out = ci.enrol_staged_bodies(
        root,
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        max_wall_s=0.0,
    )

    assert len(out) == 1
    assert cursor["after"] is not None
    assert cursor["truncated"] is True


def test_learned_tenancy_keeps_the_default_namespace_for_an_unnamed_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A promoted default (#10180) must open the graph its record tenant names."""
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(tmp_path))
    ha._capture_recovery_learn_tenancy(
        "org-1", {"default_graph_id": "gid-d", "graph_namespace": "ns-d"}
    )
    resolved = ha._resolve_learned_tenancy(ha._capture_recovery_learned_tenancy("org-1"), None)
    assert resolved == {
        "default_graph_id": "gid-d",
        "graph_namespace": "ns-d",
    }


def test_recovery_slice_keeps_enrolling_other_tenants_when_one_index_fails(
    tmp_path: Path,
) -> None:
    """One unreadable tenant index must not head-of-line block the others.

    The blocked tenant's body is skipped (its cursor moves past it) so the
    other tenant's body is enrolled now; the blocked body is retried when the
    listing wraps to the head. Nothing is persisted for it — the listing is the
    source of truth.
    """
    root_path = tmp_path / "stage"
    root_path.mkdir()
    base = 1_800_000_000.0
    for i, org in enumerate(("org-a", "org-b", "org-a")):
        path, _sha = ci.stage_body(
            str(root_path),
            item_id=f"item-{i:04d}",
            org_id=org,
            graph="g",
            session_id=f"s-{i}",
            enqueued_at=base + i,
            payload={"turns": ["x"]},
            graph_id="gid-1",
        )
        os.utime(path, (base + i, base + i))
    rows: list[dict] = []
    cursor: dict = {}

    out = ci.enrol_staged_bodies(
        str(root_path),
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: None if org_id == "org-b" else set(),
    )

    enrolled_ids = sorted(r["item_id"] for r in out)
    assert enrolled_ids == ["item-0000", "item-0002"]
    assert cursor["truncated"] is True
    assert "deferred" not in cursor
    already = {r["item_id"] for r in out}
    # The cursor wrapped at the listing end, so the blocked body is retried
    # from the head on the next pass — and settles once its index is readable.
    out2 = ci.enrol_staged_bodies(
        str(root_path),
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: (
            None if org_id == "org-b" else set(already)),
    )
    # The blocked tenant's index is STILL unreadable -> nothing new settles,
    # and the already-indexed bodies are skipped rather than re-enrolled.
    assert out2 == []
    already.add("item-0001")  # now its index answers
    out3 = ci.enrol_staged_bodies(
        str(root_path),
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: set(already),
    )
    assert out3 == []



def test_recovery_slice_retries_a_deferred_body_on_the_next_slice(
    tmp_path: Path,
) -> None:
    """A legacy `deferred` cursor shape is ignored, and blocked bodies retry."""
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    rows: list[dict] = []
    cursor: dict = {"deferred": [[1.0, "/nonexistent-ignored.body"]]}

    # First slice: index unreadable for every tenant -> nothing enrolled, the
    # legacy key dropped, the listing wrap clears the cursor.
    out = ci.enrol_staged_bodies(
        root,
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: None,
    )
    assert out == []
    assert "deferred" not in cursor

    # Second slice: index readable again -> every body settles from the listing.
    out2 = ci.enrol_staged_bodies(
        root,
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: set(),
    )
    assert len(out2) == 3
    assert "deferred" not in cursor
    assert cursor["truncated"] is False



def test_deferred_retries_never_consume_the_forward_scan_window(
    tmp_path: Path,
) -> None:
    """Two blocked bodies under `max_scan=2` must NOT livelock the slice.

    Charging deferred retries against `max_scan` meant every slice re-scanned
    only the deferred bodies: no forward progress, no newer body ever enrolled,
    and the sweep spinning at the fast cadence forever.
    """
    root_path = tmp_path / "stage"
    root_path.mkdir()
    base = 1_800_000_000.0
    for i, org in enumerate(("org-blocked", "org-blocked", "org-ok")):
        ci.stage_body(
            str(root_path),
            item_id=f"item-{i:04d}",
            org_id=org,
            graph="g",
            session_id=f"s-{i}",
            enqueued_at=base + i,
            payload={"turns": ["x"]},
            graph_id="gid-1",
        )
    rows: list[dict] = []
    cursor: dict = {}
    now = 1_800_010_000.0

    enrolled_ids: set[str] = set()
    for _slice in range(3):
        out = ci.enrol_staged_bodies(
            str(root_path),
            rows.append,
            now=now,
            grace_s=0,
            cursor=cursor,
            max_scan=2,
            existing_ids=lambda org_id, graph: None if org_id == "org-blocked" else set(),
        )
        enrolled_ids.update(r["item_id"] for r in out)
        if "item-0002" in enrolled_ids:
            break

    assert "item-0002" in enrolled_ids, (
        "the healthy body behind the blocked ones was never enrolled — the "
        "deferred retries consumed the whole scan window"
    )


def test_restart_rewalks_from_the_head_once_so_tenants_are_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persisted mid-backlog cursor must not drop tenant admission on restart."""
    root = tmp_path / "stage"
    root.mkdir()
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ENROL_GRACE_S", 0.0)
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: False)
    admitted: list[tuple] = []
    monkeypatch.setattr(
        ha,
        "_capture_intake_note_tenant",
        lambda org, graph, **k: admitted.append((org.get("org_id"), graph)),
    )

    base = time.time() - 5_000
    for i, org in enumerate(("org-a", "org-b")):
        path, _sha = ci.stage_body(
            str(root),
            item_id=f"item-{i}",
            org_id=org,
            graph="ns",
            session_id=f"s-{i}",
            enqueued_at=base + i,
            payload={"turns": ["x"]},
            graph_id="gid-1",
        )
        os.utime(path, (base + i, base + i))

    class _Store:
        def item_ids(self, limit=None):
            return set()

        def has_item(self, item_id: str) -> bool:
            return False

        def put_row(self, row):
            pass

    class _Proj:
        def __init__(self):
            self.store = _Store()

    class _SDK:
        def __init__(self):
            self._proj = _Proj()

        def _get_proj(self):
            return self._proj

        def close(self) -> None:
            pass

    monkeypatch.setattr(ha, "_capture_intake_open_sdk", lambda org: _SDK())
    monkeypatch.setattr(ha, "_capture_intake_for_proj", lambda proj: proj)

    # A mid-backlog cursor persisted by a previous process, pointing PAST
    # org-a's only body.
    ha._capture_recovery_store_cursor(
        str(root),
        {
            "after": [base + 1, str(root / "org-b" / "item-1.body")],
            "truncated": True,
        },
    )
    monkeypatch.setattr(ha, "_CAPTURE_RECOVERY_CURSOR_WARMED", False)
    ha._capture_intake_enrol_sync()
    assert ("org-a", "ns") in admitted, (
        "the tenant whose body precedes the restored cursor was never admitted"
    )


def test_read_staged_meta_treats_non_utf8_and_nested_headers_as_unreadable(
    tmp_path: Path,
) -> None:
    """A corrupt/foreign header is StagedBodyUnavailable — never an escape.

    `readline` on a non-UTF-8 first line raises UnicodeDecodeError (a
    ValueError, not OSError) and a deeply nested header raises RecursionError
    (not ValueError); either escaping would abort the whole recovery slice.
    """
    non_utf8 = tmp_path / "bad-utf8.body"
    non_utf8.write_bytes(b"\xff\xfe not utf8 {\n")
    with pytest.raises(ci.StagedBodyUnavailable):
        ci.read_staged_meta(str(non_utf8))

    nested = tmp_path / "nested.body"
    nested.write_text("[" * (ci.CAPTURE_RECOVERY_MAX_HEADER_BYTES // 2) + "\n")
    with pytest.raises(ci.StagedBodyUnavailable):
        ci.read_staged_meta(str(nested))


def test_blocked_entries_never_rewind_or_pin_the_persisted_cursor(
    tmp_path: Path,
) -> None:
    """Blocked entries advance the cursor past them; no memory is needed.

    A legacy `deferred` list from an older cursor file is discarded rather than
    rewinding the position: the listing re-walk retries blocked bodies, so the
    cursor only ever moves monotonically forward.
    """
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    listing = ci.staged_body_paths(root)
    cursor = {
        "after": [float(listing[1][1]), listing[1][0]],
        "deferred": [[float(listing[0][1]), listing[0][0]]],
    }
    rows: list[dict] = []
    before = list(cursor["after"])

    ci.enrol_staged_bodies(
        root,
        rows.append,
        now=1_800_010_000.0,
        grace_s=0,
        cursor=cursor,
        existing_ids=lambda org_id, graph: None,
        max_scan=4,
    )

    assert "deferred" not in cursor
    # The one entry after the restored cursor was blocked (unreadable index);
    # it advanced the cursor to the listing end, which wrapped/cleared it so
    # the next pass retries from the head. A legacy deferred list cannot rewind.
    assert cursor.get("after") is None
    assert cursor["truncated"] is True
    assert before == [float(listing[1][1]), listing[1][0]]



def test_entries_unreached_by_a_slice_stay_ahead_of_the_cursor(
    tmp_path: Path,
) -> None:
    """A wall/cap break leaves the cursor on the last PROCESSED entry only.

    Unprocessed entries stay after the cursor in the listing, so the next slice
    resumes at them without any persisted deferred memory.
    """
    _stage(tmp_path, 3)
    root = str(tmp_path / "stage")
    listing = ci.staged_body_paths(root)
    cursor: dict = {}
    rows: list[dict] = []

    out1 = ci.enrol_staged_bodies(
        root, rows.append, now=1_800_010_000.0, grace_s=0,
        cursor=cursor, existing_ids=lambda org_id, graph: set(),
        max_wall_s=0.0)
    assert len(out1) == 1
    assert cursor["after"][1] == listing[0][0]
    assert "deferred" not in cursor

    # The next slice resumes exactly after the first entry.
    out2 = ci.enrol_staged_bodies(
        root, rows.append, now=1_800_010_000.0, grace_s=0,
        cursor=cursor, existing_ids=lambda org_id, graph: set(),
        max_wall_s=0.0)
    assert [m["item_id"] for m in out2] == ["item-0001"]
    assert cursor["after"][1] == listing[1][0]



def test_recovery_never_loses_blocked_bodies_beyond_the_old_deferred_cap(
    tmp_path: Path,
) -> None:
    """More blocked bodies than the old 8192 keep-cap are all retried (P1).

    The deferred list is gone — the stage listing is the source of truth — so
    there is no cap to overflow and no body to lose behind the cursor. Every
    one of 8,300 blocked bodies settles once the index becomes readable.
    """
    root_path = tmp_path / "stage"
    org_dir = root_path / "org-many"
    org_dir.mkdir(parents=True)
    base = 1_800_000_000.0
    n = 8_300
    header = ci._envelope_header(
        item_id="", org_id="org-many", graph="g", session_id="s",
        enqueued_at=base, graph_id="gid-many")
    for i in range(n):
        meta = dict(header, item_id=f"item-{i:05d}", enqueued_at=base + i)
        path = org_dir / f"item-{i:05d}.body"
        path.write_text(
            json.dumps(meta, separators=(",", ":"), sort_keys=True)
            + "\n{}", encoding="utf-8")
        os.utime(path, (base + i, base + i))

    cursor: dict = {}
    out = ci.enrol_staged_bodies(
        str(root_path), lambda row: None,
        now=1_800_010_000.0, grace_s=0, cursor=cursor,
        existing_ids=lambda org_id, graph: None)
    assert out == []
    assert "deferred" not in cursor, (
        "a deferred list came back — a bounded memory cannot remember an "
        "unbounded blocked backlog"
    )
    assert cursor["truncated"] is True

    settled = ci.enrol_staged_bodies(
        str(root_path), lambda row: None,
        now=1_800_010_000.0, grace_s=0, cursor=cursor,
        existing_ids=lambda org_id, graph: set(), limit=n + 1)
    assert len(settled) == n, (
        f"{n - len(settled)} blocked bodies were lost behind the cursor"
    )
    assert "deferred" not in cursor


def test_permanently_blocked_backlog_never_blocks_healthy_bodies_or_loses_one(
    tmp_path: Path,
) -> None:
    """Blocked bodies neither pin the window nor get forgotten (P1)."""
    root_path = tmp_path / "stage"
    root_path.mkdir()
    base = 1_800_000_000.0
    for i in range(6):
        path, _sha = ci.stage_body(
            str(root_path), item_id=f"blk-{i:04d}", org_id="org-blocked",
            graph="g", session_id=f"s-b{i}", enqueued_at=base + i,
            payload={"turns": ["x"]}, graph_id="gid-1")
        os.utime(path, (base + i, base + i))
    healthy_path, _sha = ci.stage_body(
        str(root_path), item_id="ok-0000", org_id="org-ok",
        graph="g", session_id="s-ok", enqueued_at=base + 6,
        payload={"turns": ["x"]}, graph_id="gid-1")
    os.utime(healthy_path, (base + 6, base + 6))

    cursor: dict = {}
    enrolled: list[str] = []
    readable = False

    def _ids(org_id, graph):
        if org_id == "org-blocked" and not readable:
            return None
        return {e for e in enrolled}

    rows: list[dict] = []
    for _slice in range(6):
        out = ci.enrol_staged_bodies(
            str(root_path), lambda row: None, now=1_800_010_000.0,
            grace_s=0, cursor=cursor, max_scan=2, existing_ids=_ids)
        enrolled.extend(m["item_id"] for m in out)
        if "ok-0000" in enrolled:
            break
        # The blocked tenant's body is recorded as already-indexed on its own
        # row list only when it settles; emulate the store seeing them.
    assert "ok-0000" in enrolled, (
        "a healthy body behind a permanently blocked tenant was never reached"
    )

    readable = True
    for _slice in range(10):
        out = ci.enrol_staged_bodies(
            str(root_path), lambda row: None, now=1_800_010_000.0,
            grace_s=0, cursor=cursor, max_scan=2,
            existing_ids=lambda org_id, graph: set(enrolled))
        enrolled.extend(m["item_id"] for m in out)
        if all(f"blk-{i:04d}" in enrolled for i in range(6)):
            break
    assert all(f"blk-{i:04d}" in enrolled for i in range(6)), (
        "blocked bodies were lost once their tenant index became readable"
    )
    assert "deferred" not in cursor
    assert len(rows) == 0


def test_recovery_cursor_is_persisted_under_the_stage_root(
    tmp_path: Path,
) -> None:
    """The slice cursor survives a restart (written atomically, readable back)."""
    cursor = {"after": [1.0, "/x.body"], "truncated": True}
    ha._capture_recovery_store_cursor(str(tmp_path), cursor)
    assert ha._capture_recovery_load_cursor(str(tmp_path)) == cursor
    assert (tmp_path / ha._CAPTURE_RECOVERY_CURSOR_FILE).exists()


def test_recovery_slice_settles_an_unreadable_header_instead_of_wedging(
    tmp_path: Path,
) -> None:
    """A bad header is SETTLED, so the bodies behind it are still reached.

    With `max_scan == the number of unreadable heads` a slice that never
    advanced past them would re-read the same files every 5 s forever and never
    enrol a valid body behind them.
    """
    root = tmp_path / "stage"
    bad_dir = root / "org-1-bad"
    bad_dir.mkdir(parents=True)
    stage_root = str(root)
    bad: list[Path] = []
    for i in range(2):
        path = bad_dir / f"bad-{i}.body"
        path.write_text("x" * (ci.CAPTURE_RECOVERY_MAX_HEADER_BYTES + 64), encoding="utf-8")
        os.utime(path, (1_800_000_000.0 + i, 1_800_000_000.0 + i))
        bad.append(path)
    valid, _sha = ci.stage_body(
        stage_root,
        item_id="item-valid",
        org_id="org-1",
        graph="g",
        session_id="s-valid",
        enqueued_at=1_800_000_100.0,
        payload={"turns": ["x"]},
        graph_id="gid-1",
    )
    os.utime(valid, (1_800_000_100.0, 1_800_000_100.0))

    rows: list[dict] = []
    cursor: dict = {}
    now = 1_800_010_000.0
    first = ci.enrol_staged_bodies(
        stage_root, rows.append, now=now, grace_s=0, cursor=cursor, max_scan=2
    )
    assert first == [], "an unreadable header must not be enrolled"
    assert cursor["after"] == [1_800_000_001.0, str(bad[1])], (
        "the slice must settle the unreadable heads and advance past them"
    )
    assert cursor["truncated"] is True

    second = ci.enrol_staged_bodies(
        stage_root, rows.append, now=now, grace_s=0, cursor=cursor, max_scan=2
    )
    assert len(second) == 1, "the valid body behind the bad heads was starved"
    assert cursor["truncated"] is False


def test_abandoned_bounded_await_consumes_the_worker_exception() -> None:
    """An abandoned tail must not log 'Future exception was never retrieved'.

    A refusal tail that raises AFTER its bound expired is the normal case when
    the backend is down; on a long-lived loop asyncio would log an unretrieved
    exception for each one.
    """
    gate = threading.Event()

    def _boom():
        gate.wait(2.0)
        raise RuntimeError("backend down")

    loop_errors: list[dict] = []

    async def _run():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
        cfut = ha._submit_off_loop(ha._CAPTURE_REFUSAL_EXECUTOR, _boom)
        ok, value = await ha._await_bounded(cfut, 0.05)
        assert ok is False and value is None
        gate.set()
        deadline = time.monotonic() + 3.0
        while not cfut.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        del cfut
        import gc

        gc.collect()
        await asyncio.sleep(0.05)

    try:
        asyncio.run(_run())
    finally:
        gate.set()
    assert loop_errors == [], f"the abandoned worker's exception was never retrieved: {loop_errors}"


def test_recovery_rewind_stops_at_the_failed_entry_not_the_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed WRITE rewinds the cursor to the failed entry, never to the head.

    Rewinding to the head re-walks only the first `max_scan` bodies from the
    start of the listing, so a persistently failing tenant starves every body
    sorted after it.
    """
    root = tmp_path / "stage"
    root.mkdir()
    monkeypatch.setattr(ha, "_capture_intake_stage_root", lambda: str(root))
    monkeypatch.setattr(ha, "_CAPTURE_INTAKE_ENROL_GRACE_S", 0.0)
    monkeypatch.setattr("tortoise.supabase_control.is_supabase_enabled", lambda: False)
    monkeypatch.setattr(ha, "_capture_intake_note_tenant", lambda *a, **k: None)

    base = time.time() - 5_000
    ok_paths: list[tuple[str, float]] = []
    for i, (org, graph, gid) in enumerate(
        [
            ("org-ok", "ns-a", "gid-a"),
            ("org-ok", "ns-a", "gid-a"),
            ("org-bad", "ns-b", "gid-b"),
            ("org-ok", "ns-a", "gid-a"),
        ]
    ):
        path, _sha = ci.stage_body(
            str(root),
            item_id=f"item-{i}",
            org_id=org,
            graph=graph,
            session_id=f"s-{i}",
            enqueued_at=base + i,
            payload={"turns": ["x"]},
            graph_id=gid,
        )
        os.utime(path, (base + i, base + i))
        ok_paths.append((path, base + i))

    class _Store:
        def __init__(self, org: str) -> None:
            self.org = org

        def item_ids(self, limit=None):
            return set()

        def has_item(self, item_id: str) -> bool:
            return False

        def put_row(self, row):
            if self.org == "org-bad":
                raise RuntimeError("this tenant's write always fails")

    class _Proj:
        def __init__(self, store) -> None:
            self.store = store

    class _SDK:
        def __init__(self, org: str) -> None:
            self._proj = _Proj(_Store(org))

        def _get_proj(self):
            return self._proj

        def close(self) -> None:
            pass

    monkeypatch.setattr(ha, "_capture_intake_open_sdk", lambda org: _SDK(str(org["org_id"])))
    monkeypatch.setattr(ha, "_capture_intake_for_proj", lambda proj: proj)

    ha._capture_recovery_store_cursor(str(root), {})
    ha._capture_intake_enrol_sync()
    cursor = ha._capture_recovery_load_cursor(str(root))

    # The failed entry is `item-2`; the cursor rewinds to the entry BEFORE it
    # (`item-1`), never to the head, so the next slice starts at the failure.
    assert cursor["after"] == [base + 1, str(ok_paths[1][0])], cursor
    assert cursor["truncated"] is True
