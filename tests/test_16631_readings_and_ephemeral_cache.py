"""#16631 — goal-reading unit/freshness/rebuild hardening + D3-D EphemeralCache.

Coarse-grained regression coverage (AGENTS.md: one test per functionality):

1. Goal judgement unit compatibility (fail-closed ``unit_mismatch``,
   case-insensitive/trimmed match, unitless target back-compat, dwell guard)
   and freshness window (``max_age_s`` + ``now`` clock, ``stale_reading``,
   target-declared ``maxAgeSeconds``, undated fail-closed).
2. Reading schema (``CommitEvent`` typed ``value``/``unit`` without disturbing
   existing canonical hashes) and ``rebuild_all`` parity for reading
   ``value``/``unit`` + ``(Source)-[:references]->(Event)`` provenance across
   both ``measurement`` (inline ``source``) and ``decisionReading``.
3. ``EphemeralCache`` TTL expiry, ``ttl_s <= 0`` strict pass-through bypass,
   ``policy_epoch``/principal composite-key isolation, hard ``max_bytes`` LRU
   eviction, and ``max_entry_bytes`` oversized-entry skip.
4. ``EphemeralCache`` concurrent ``asyncio`` and sync singleflight coalescing
   (1 upstream call for N waiters, errors never cached, cancellation safety).
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from tortoise import decision_readings
from tortoise.commit_schema import CommitEvent, compute_client_commit_id
from tortoise.ephemeral_cache import (
    MISSING,
    EphemeralCache,
    estimate_size_bytes,
)
from tortoise.goal_judgement import (
    REASON_STALE_READING,
    REASON_UNIT_MISMATCH,
    Reading,
    Target,
    compare,
    is_reading_stale,
    judge,
    judge_and_record,
    latest_readings,
    units_compatible,
)
from tortoise.sdk import TortoiseSDK


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ── 1. Goal judgement: unit compatibility & freshness guards ─────────────────


def test_goal_judgement_unit_compatibility_and_freshness_guards(tmp_path):
    """Unit mismatch and stale readings fail closed without mutating goalState."""
    # Unit compatibility helper semantics
    assert units_compatible("ms", "ms") is True
    assert units_compatible(" MS ", "ms") is True
    assert units_compatible("minutes", None) is True  # back-compat: unitless target
    assert units_compatible(None, None) is True
    assert units_compatible("ms", "s") is False
    assert units_compatible("USD", "EUR") is False
    assert units_compatible(None, "ms") is False  # unit-pinned target rejects unitless

    # Pure compare(): unit mismatch fails closed without comparing raw numbers
    ms_target = Target(comparator="<=", threshold=200.0, unit="ms")
    s_reading = Reading(value=5.0, reading_id="r-s", unit="s", started_at="2026-12-17T10:00:00Z")
    mismatched = compare([s_reading], ms_target)
    assert (mismatched.state, mismatched.reason, mismatched.comparison, mismatched.flipped) == (
        "unknown",
        REASON_UNIT_MISMATCH,
        None,
        False,
    )

    # Matching unit (case-insensitive / trimmed) evaluates cleanly
    ms_reading = Reading(
        value=150.0, reading_id="r-ms", unit=" MS ", started_at="2026-12-17T10:00:00Z"
    )
    matched = compare([ms_reading], ms_target)
    assert (matched.state, matched.comparison, matched.flipped) == ("met", True, True)

    # Dwell run cannot be satisfied across mismatched units
    dwell_target = Target(comparator="<=", threshold=200.0, dwell=2, unit="ms")
    dwell_mixed = compare(
        [
            Reading(value=250.0, reading_id="r2", unit="ms", started_at="2026-12-17T10:05:00Z"),
            Reading(value=250.0, reading_id="r1", unit="s", started_at="2026-12-17T10:00:00Z"),
        ],
        dwell_target,
        previous_state="met",
    )
    assert dwell_mixed.dwell_satisfied is False
    assert dwell_mixed.state == "met"
    assert dwell_mixed.flipped is False

    # Freshness / staleness guard (explicit clock + target-declared maxAgeSeconds)
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    fresh = Reading(value=100.0, reading_id="r-fresh", unit="ms", started_at="2026-12-17T11:55:00Z")
    stale = Reading(value=100.0, reading_id="r-stale", unit="ms", started_at="2026-12-17T10:00:00Z")
    undated = Reading(value=100.0, reading_id="r-nodate", unit="ms", started_at=None)

    assert is_reading_stale(fresh, 600.0, now=now) is False
    assert is_reading_stale(stale, 600.0, now=now) is True
    assert is_reading_stale(undated, 600.0, now=now) is True

    stale_j = compare([stale], ms_target, max_age_s=600.0, now=now)
    assert (stale_j.state, stale_j.reason, stale_j.comparison, stale_j.flipped) == (
        "unknown",
        REASON_STALE_READING,
        None,
        False,
    )
    fresh_j = compare([fresh], ms_target, max_age_s=600.0, now=now)
    assert (fresh_j.state, fresh_j.comparison) == ("met", True)

    # Declared precedence: unit conflict wins over staleness (table rows 0a/0b)
    both_bad = compare([stale], Target(comparator="<=", threshold=200.0, unit="s"),
                       max_age_s=600.0, now=now)
    assert (both_bad.state, both_bad.reason) == ("unknown", REASON_UNIT_MISMATCH)

    # Dwell cannot flip using a stale older reading
    dwell_stale = compare([
        Reading(value=250.0, reading_id="r-f", unit="ms", started_at="2026-12-17T11:55:00Z"),
        Reading(value=250.0, reading_id="r-old", unit="ms", started_at="2026-12-17T08:00:00Z"),
    ], dwell_target, previous_state="met", max_age_s=600.0, now=now)
    assert dwell_stale.dwell_satisfied is False
    assert dwell_stale.state == "met"

    # Invalid max_age_s rejected eagerly
    with pytest.raises(ValueError):
        Target(comparator="<=", threshold=10.0, max_age_s=-1.0)
    with pytest.raises(ValueError):
        compare([fresh], ms_target, max_age_s=-5.0, now=now)

    # End-to-end graph path via Target.from_node + judge_and_record
    sdk = TortoiseSDK(
        str(tmp_path / "judge.db"),
        event_log_path=str(tmp_path / "judge.jsonl"),
    )
    try:
        indicator = sdk._create_object("API p95 latency", objectKind="workflow")
        target_node = sdk._create_object(
            "Latency <= 200ms",
            objectKind="target",
            comparator="<=",
            threshold=200.0,
            dwell=1,
            unit="ms",
            maxAgeSeconds=3600,
        )
        goal = sdk._create_object("API is fast", objectKind="goal", goalState="active")
        target = Target.from_node(target_node)
        assert target.unit == "ms"
        assert target.max_age_s == 3600.0

        # Mismatched reading in seconds (5.0 <= 200.0 numerically!) must fail closed
        sdk._create_event(
            "Wrong unit reading",
            "measurement",
            value=5.0,
            unit="s",
            startedAt="2026-12-17T11:50:00Z",
            aboutObject=indicator["id"],
        )
        res_bad = judge_and_record(
            sdk,
            goal_id=goal["id"],
            indicator_id=indicator["id"],
            target=target,
            now="2026-12-17T12:00:00Z",
        )
        assert res_bad["written"] is False
        assert res_bad["goalState"] is None
        assert res_bad["judged"]["state"] == "unknown"
        assert res_bad["judged"]["reason"] == REASON_UNIT_MISMATCH
        assert sdk.get_entity(goal["id"])["goalState"] == "active"

        # Matching-unit reading that is stale fails closed as stale_reading
        sdk._create_event(
            "Fresh-at-wrong-time reading",
            "measurement",
            value=120.0,
            unit="ms",
            startedAt="2026-12-17T11:55:00Z",
            aboutObject=indicator["id"],
        )
        res_stale = judge_and_record(
            sdk,
            goal_id=goal["id"],
            indicator_id=indicator["id"],
            target=target,
            now="2026-12-17T15:00:00Z",
        )
        assert res_stale["written"] is False
        assert res_stale["judged"]["state"] == "unknown"
        assert res_stale["judged"]["reason"] == REASON_STALE_READING

        # Same reading evaluated within its freshness window succeeds and caches goalState
        res_ok = judge_and_record(
            sdk,
            goal_id=goal["id"],
            indicator_id=indicator["id"],
            target=target,
            now="2026-12-17T12:00:00Z",
        )
        assert res_ok["written"] is True
        assert res_ok["judged"]["state"] == "met"
        assert sdk.get_entity(goal["id"])["goalState"] == "met"
    finally:
        sdk.close()


# ── 2. Reading event schema & rebuild_all provenance parity ──────────────────


def test_reading_schema_and_rebuild_all_provenance_parity(tmp_path):
    """CommitEvent carries typed value/unit and rebuild_all preserves reading->Source."""
    # CommitEvent accepts typed value/unit cleanly for measurement & decisionReading
    m_ev = CommitEvent(
        id="ev_" + "1" * 32,
        eventKind="measurement",
        content="p95 latency = 142.5 ms",
        source_ref="metrics.json",
        value=142.5,
        unit=" ms ",
    )
    assert m_ev.value == 142.5
    assert m_ev.unit == "ms"

    d_ev = CommitEvent(
        id="ev_" + "2" * 32,
        eventKind="decisionReading",
        content="option A close reading",
        source_ref="decision.json",
        value=0.81,
        unit="confidence",
    )
    assert d_ev.value == 0.81
    assert d_ev.unit == "confidence"

    # Rejects bool / non-finite value and unknown extra fields (extra="forbid" intact)
    with pytest.raises(ValidationError):
        CommitEvent(
            id="ev_" + "3" * 32,
            eventKind="measurement",
            content="bool value",
            source_ref="m.json",
            value=True,
        )
    with pytest.raises(ValidationError):
        CommitEvent(
            id="ev_" + "4" * 32,
            eventKind="measurement",
            content="nan value",
            source_ref="m.json",
            value=math.nan,
        )
    with pytest.raises(ValidationError):
        CommitEvent(
            id="ev_" + "5" * 32,
            eventKind="measurement",
            content="stray prop",
            source_ref="m.json",
            unknownField="nope",
        )

    # Canonical commit ID stability when value/unit are omitted vs present
    plain_ev = CommitEvent(
        id="ev_" + "6" * 32,
        eventKind="occurrence",
        content="plain event",
        source_ref="s.json",
    )
    plain_dict = {
        "id": plain_ev.id,
        "eventKind": plain_ev.eventKind,
        "content": plain_ev.content,
        "about_entities": [],
    }
    assert compute_client_commit_id("sess-1", [], [], [], "", "", [plain_ev]) == (
        compute_client_commit_id("sess-1", [], [], [], "", "", [plain_dict])
    )
    assert compute_client_commit_id("sess-1", [], [], [], "", "", [m_ev]) != (
        compute_client_commit_id("sess-1", [], [], [], "", "", [plain_ev])
    )

    # Plain-dict hashing mirrors the validators: int value -> float, padded or
    # blank unit -> trimmed/omitted, so client and server agree on the id.
    m_dict = {
        "id": m_ev.id,
        "eventKind": m_ev.eventKind,
        "content": m_ev.content,
        "about_entities": [],
        "value": 142.5,
        "unit": " ms ",
    }
    assert compute_client_commit_id("sess-1", [], [], [], "", "", [m_dict]) == (
        compute_client_commit_id("sess-1", [], [], [], "", "", [m_ev])
    )
    int_ev = CommitEvent(
        id="ev_" + "7" * 32,
        eventKind="measurement",
        content="integer value, blank unit",
        source_ref="metrics.json",
        value=1,
        unit="   ",
    )
    assert int_ev.value == 1.0 and int_ev.unit is None
    int_dict = {
        "id": int_ev.id,
        "eventKind": int_ev.eventKind,
        "content": int_ev.content,
        "about_entities": [],
        "value": 1,
        "unit": "   ",
    }
    int_dict_clean = {
        "id": int_ev.id,
        "eventKind": int_ev.eventKind,
        "content": int_ev.content,
        "about_entities": [],
        "value": 1.0,
    }
    assert compute_client_commit_id("sess-1", [], [], [], "", "", [int_ev]) == (
        compute_client_commit_id("sess-1", [], [], [], "", "", [int_dict])
    ) == compute_client_commit_id("sess-1", [], [], [], "", "", [int_dict_clean])

    # Graph live == rebuild_all parity for measurement + decisionReading provenance
    sdk = TortoiseSDK(
        str(tmp_path / "rebuild.db"),
        event_log_path=str(tmp_path / "journal.jsonl"),
    )
    try:
        indicator = sdk._create_object("Checkout latency", objectKind="workflow")
        target_node = sdk._create_object(
            "Checkout <= 250ms",
            objectKind="target",
            comparator="<=",
            threshold=250.0,
            unit="ms",
        )
        goal = sdk._create_object("Checkout is fast", objectKind="goal", goalState="active")
        target = Target.from_node(target_node)

        source_url = "https://metrics.example.test/checkout/run-42"
        created = sdk.create_entity(
            type="event",
            name="Checkout run 42",
            eventKind="measurement",
            value=180.5,
            unit="ms",
            startedAt="2026-12-17T10:00:00Z",
            aboutObject=indicator["id"],
            source={"url": source_url},
        )
        reading_id = created["node"]["eventId"]

        # Conclude a decision to produce decisionReading events with decision:<id> Source
        filed = sdk._write_question(["Option A", "Option B"], ["A is faster"], 0)
        decision_id = filed["decision_id"]
        decision_source_url = f"decision:{decision_id}"

        def _measurement_source_links() -> list[str]:
            rows = sdk._get_proj().g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event) "
                "WHERE e.id = $eid OR e.eventId = $eid RETURN s.url",
                params={"eid": reading_id},
            ).result_set
            return [r[0] for r in rows]

        def _decision_source_links() -> list[str]:
            rows = sdk._get_proj().g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event) "
                "WHERE e.decisionId = $d AND e.eventKind = $k RETURN s.url",
                params={"d": decision_id, "k": decision_readings.READING_EVENT_KIND},
            ).result_set
            return [r[0] for r in rows]

        assert _measurement_source_links() == [source_url]
        assert _decision_source_links() == [decision_source_url, decision_source_url]
        live_readings = latest_readings(sdk, indicator["id"])
        assert len(live_readings) == 1
        assert (live_readings[0].value, live_readings[0].unit) == (180.5, "ms")

        # Full destructive rebuild from JSONL journal
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)

        # Verify measurement value, unit, aboutObject, judgement, AND reading->Source survived
        rebuilt_readings = latest_readings(sdk, indicator["id"])
        assert len(rebuilt_readings) == 1
        assert (rebuilt_readings[0].value, rebuilt_readings[0].unit) == (180.5, "ms")
        assert _measurement_source_links() == [source_url]
        rebuilt_j = judge(
            sdk,
            indicator_id=indicator["id"],
            target=target,
            goal_id=goal["id"],
            max_age_s=3600,
            now="2026-12-17T10:30:00Z",
        )
        assert rebuilt_j.state == "met"

        # Verify decisionReading value, unit, AND decision:<id> Source link survived rebuild
        rebuilt_close = decision_readings.stored_close_readings(sdk, decision_id)
        assert len(rebuilt_close) == 2
        assert all(r.get("unit") == decision_readings.CONFIDENCE_UNIT for r in rebuilt_close)
        assert _decision_source_links() == [decision_source_url, decision_source_url]
    finally:
        sdk.close()


# ── 3. EphemeralCache: TTL, ttl=0 bypass, policy_epoch, hard byte caps ──────


def test_ephemeral_cache_ttl_bypass_policy_epoch_and_byte_bounds():
    """Verify TTL expiry, strict ttl<=0 bypass, policy_epoch isolation, and hard byte caps."""
    clock = _FakeClock(1000.0)
    cache = EphemeralCache(max_bytes=2048, max_entry_bytes=768, clock=clock)

    # Composite key collision resistance + scoped policy_epoch / principal isolation
    assert EphemeralCache.make_key("a:b", "c") != EphemeralCache.make_key("a", "b:c")
    assert EphemeralCache.make_key("a", key_salt=b"s1") != EphemeralCache.make_key(
        "a", key_salt=b"s2"
    )
    k_e1 = EphemeralCache.make_scoped_key(
        org_id="org-1",
        principal_id="user-a",
        policy_epoch=1,
        connector_id="notion",
        external_ref_id="page-42",
        field_mask_hash="mask-v1",
    )
    k_e2 = EphemeralCache.make_scoped_key(
        org_id="org-1",
        principal_id="user-a",
        policy_epoch=2,
        connector_id="notion",
        external_ref_id="page-42",
        field_mask_hash="mask-v1",
    )
    k_other_principal = EphemeralCache.make_scoped_key(
        org_id="org-1",
        principal_id="user-b",
        policy_epoch=1,
        connector_id="notion",
        external_ref_id="page-42",
        field_mask_hash="mask-v1",
    )
    assert len({k_e1, k_e2, k_other_principal}) == 3

    # Basic caching (including None), policy_epoch bump = instant O(1) miss, TTL expiry
    assert cache.set(k_e1, {"title": "Quarterly Plan"}, ttl_s=30.0) is True
    assert cache.get(k_e1) == {"title": "Quarterly Plan"}
    assert cache.get(k_e2) is MISSING  # policy_epoch bump orphans old entry immediately
    assert cache.get(k_other_principal) is MISSING  # zero cross-principal sharing

    k_none = EphemeralCache.make_key("none-holder")
    assert cache.set(k_none, None, ttl_s=10.0) is True
    assert cache.get(k_none) is None  # distinguished from MISSING

    # ttl_s <= 0 is a strict pass-through bypass (neither reads nor writes)
    fetch_calls = 0

    def _fetch_fresh() -> str:
        nonlocal fetch_calls
        fetch_calls += 1
        return f"live-{fetch_calls}"

    # Even though k_e1 is currently cached and unexpired, ttl_s=0 MUST NOT read it
    assert cache.get_or_fetch(k_e1, _fetch_fresh, ttl_s=0) == "live-1"
    assert cache.get_or_fetch(k_e1, _fetch_fresh, ttl_s=-5) == "live-2"
    assert fetch_calls == 2
    assert cache.get(k_e1) == {"title": "Quarterly Plan"}  # cached value untouched by bypass

    k_zero = EphemeralCache.make_key("zero-ttl-connector")
    assert cache.set(k_zero, "secret-payload", ttl_s=0) is False
    assert cache.get(k_zero) is MISSING
    assert cache.get_or_fetch(k_zero, _fetch_fresh, ttl_s=0) == "live-3"
    assert cache.get(k_zero) is MISSING  # never written

    # Monotonic TTL expiry
    clock.advance(10.0)
    assert cache.get(k_none) is MISSING  # expired at t=1010
    assert cache.get(k_e1) == {"title": "Quarterly Plan"}  # still valid until t=1030
    clock.advance(20.0)
    assert cache.get(k_e1) is MISSING  # expired at t=1030
    assert cache.current_bytes == 0

    # Oversized entry (> max_entry_bytes) skipped cleanly without evicting existing entries
    small_cache = EphemeralCache(max_bytes=1200, max_entry_bytes=500, clock=clock)
    k1 = EphemeralCache.make_key("k1")
    k2 = EphemeralCache.make_key("k2")
    k3 = EphemeralCache.make_key("k3")
    k4 = EphemeralCache.make_key("k4")
    k_big = EphemeralCache.make_key("k-big")

    assert small_cache.set(k1, "a" * 100, ttl_s=60.0) is True
    bytes_after_k1 = small_cache.current_bytes
    assert bytes_after_k1 <= small_cache.max_bytes

    nested_big = {"chunks": ["x" * 200, "y" * 200, "z" * 200]}
    assert estimate_size_bytes(nested_big) > small_cache.max_entry_bytes
    big_returned = small_cache.get_or_fetch(k_big, lambda: nested_big, ttl_s=60.0)
    assert big_returned == nested_big
    assert small_cache.get(k_big) is MISSING  # not cached
    assert small_cache.get(k1) == "a" * 100  # existing entry NOT evicted
    assert small_cache.current_bytes == bytes_after_k1
    assert small_cache.stats().oversized_skips == 1

    # Hard max_bytes LRU eviction: touch k1 so k2 becomes least-recently-used
    assert small_cache.set(k2, "b" * 100, ttl_s=60.0) is True
    assert small_cache.set(k3, "c" * 100, ttl_s=60.0) is True
    assert small_cache.current_bytes <= small_cache.max_bytes
    assert small_cache.get(k1) == "a" * 100  # refresh k1 recency
    assert small_cache.set(k4, "d" * 100, ttl_s=60.0) is True
    assert small_cache.current_bytes <= small_cache.max_bytes
    assert small_cache.stats().evictions >= 1
    assert small_cache.get(k2) is MISSING  # LRU evicted before k1/k4
    assert small_cache.get(k4) == "d" * 100


# ── 4. EphemeralCache: asyncio & sync singleflight coalescing ───────────────


def test_ephemeral_cache_async_and_sync_singleflight_coalescing():
    """Concurrent identical misses coalesce to 1 upstream call; errors never cache."""
    clock = _FakeClock(5000.0)
    cache = EphemeralCache(max_bytes=1024 * 1024, max_entry_bytes=64 * 1024, clock=clock)

    async def _run_async_suite() -> None:
        # (a) N concurrent identical misses -> 1 upstream call
        key = EphemeralCache.make_key("async-sf-ok")
        calls = 0
        gate = asyncio.Event()

        async def _slow_fetch() -> dict[str, int]:
            nonlocal calls
            calls += 1
            await gate.wait()
            return {"count": calls}

        tasks = [
            asyncio.create_task(cache.get_or_fetch_async(key, _slow_fetch, ttl_s=60.0))
            for _ in range(10)
        ]
        await asyncio.sleep(0)
        assert cache.stats().inflight_async == 1
        gate.set()
        results = await asyncio.gather(*tasks)
        assert calls == 1
        assert all(r == {"count": 1} for r in results)
        assert cache.stats().inflight_async == 0
        assert cache.stats().coalesced_hits == 9

        # Subsequent call hits cache without touching upstream
        again = await cache.get_or_fetch_async(key, _slow_fetch, ttl_s=60.0)
        assert again == {"count": 1}
        assert calls == 1

        # (b) Async ttl_s <= 0 bypasses cache AND singleflight
        bypass_val = await cache.get_or_fetch_async(
            key, lambda: asyncio.sleep(0, result={"count": 99}), ttl_s=0
        )
        assert bypass_val == {"count": 99}
        assert cache.get(key) == {"count": 1}  # cached entry untouched

        # (c) Upstream error propagates to all waiters and is NEVER cached
        err_key = EphemeralCache.make_key("async-sf-err")
        err_calls = 0
        err_gate = asyncio.Event()

        async def _failing_fetch() -> str:
            nonlocal err_calls
            err_calls += 1
            await err_gate.wait()
            raise RuntimeError("upstream 429")

        err_tasks = [
            asyncio.create_task(cache.get_or_fetch_async(err_key, _failing_fetch, ttl_s=60.0))
            for _ in range(5)
        ]
        await asyncio.sleep(0)
        err_gate.set()
        outcomes = await asyncio.gather(*err_tasks, return_exceptions=True)
        assert err_calls == 1
        assert all(isinstance(o, RuntimeError) and "429" in str(o) for o in outcomes)
        assert cache.get(err_key) is MISSING
        assert cache.stats().inflight_async == 0

        # Retry after error executes a fresh upstream call and caches cleanly
        recovered = await cache.get_or_fetch_async(
            err_key, lambda: asyncio.sleep(0, result="recovered"), ttl_s=60.0
        )
        assert recovered == "recovered"
        assert cache.get(err_key) == "recovered"

        # (d) Cancelling one waiter does not abort the shared flight for surviving waiters
        cancel_key = EphemeralCache.make_key("async-sf-cancel")
        cancel_gate = asyncio.Event()

        async def _cancellable_fetch() -> str:
            await cancel_gate.wait()
            return "survived"

        t1 = asyncio.create_task(
            cache.get_or_fetch_async(cancel_key, _cancellable_fetch, ttl_s=60.0)
        )
        t2 = asyncio.create_task(
            cache.get_or_fetch_async(cancel_key, _cancellable_fetch, ttl_s=60.0)
        )
        await asyncio.sleep(0)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        cancel_gate.set()
        assert await t2 == "survived"
        assert cache.get(cancel_key) == "survived"

    asyncio.run(_run_async_suite())

    # (e) Synchronous multi-thread singleflight coalescing + error non-caching
    sync_key = EphemeralCache.make_key("sync-sf-ok")
    sync_calls = 0
    sync_calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    def _sync_fetch() -> dict[str, int]:
        nonlocal sync_calls
        with sync_calls_lock:
            sync_calls += 1
            n = sync_calls
        entered.set()
        release.wait(timeout=5.0)
        return {"sync": n}

    sync_results: list[dict[str, int]] = []
    threads = [
        threading.Thread(
            target=lambda: sync_results.append(
                cache.get_or_fetch(sync_key, _sync_fetch, ttl_s=60.0)
            )
        )
        for _ in range(6)
    ]
    coalesced_before = cache.stats().coalesced_hits
    for th in threads:
        th.start()
    assert entered.wait(timeout=5.0)
    # Deterministically wait until every sibling has coalesced onto the
    # owner's in-flight slot before releasing the upstream fetch.
    deadline = time.monotonic() + 5.0
    while cache.stats().coalesced_hits < coalesced_before + len(threads) - 1:
        assert time.monotonic() < deadline, "sibling threads never attached to sync flight"
        time.sleep(0.005)
    assert cache.stats().inflight_sync == 1
    release.set()
    for th in threads:
        th.join(timeout=5.0)
    assert sync_calls == 1
    assert len(sync_results) == 6
    assert all(r == {"sync": 1} for r in sync_results)

    # Sync error propagation and non-caching
    sync_err_key = EphemeralCache.make_key("sync-sf-err")
    with pytest.raises(ValueError, match="bad upstream"):
        cache.get_or_fetch(
            sync_err_key, lambda: (_ for _ in ()).throw(ValueError("bad upstream")), ttl_s=60.0
        )
    assert cache.get(sync_err_key) is MISSING
    assert cache.get_or_fetch(sync_err_key, lambda: "ok-after-err", ttl_s=60.0) == "ok-after-err"


# ── 5. EphemeralCache: store-failure cleanup & byte-accounting hardening ─────


def test_ephemeral_cache_sync_store_error_releases_waiters():
    """A post-fetch sizing/store failure must release sync waiters and clear the flight."""
    clock = _FakeClock(1000.0)
    cache = EphemeralCache(max_bytes=1024, max_entry_bytes=512, clock=clock)
    key = EphemeralCache.make_key("sync-sf-store-error")
    entered = threading.Event()
    release = threading.Event()
    observed: list[object] = []

    class _BoomSize:
        def __sizeof__(self) -> int:
            raise RuntimeError("size boom")

    def _owner_fetch() -> object:
        entered.set()
        assert release.wait(timeout=5.0)
        return _BoomSize()

    def _call(fetcher):
        try:
            observed.append(cache.get_or_fetch(key, fetcher, ttl_s=60.0))
        except BaseException as exc:
            observed.append(exc)

    owner = threading.Thread(target=_call, args=(_owner_fetch,))
    owner.start()
    assert entered.wait(timeout=5.0)

    sibling_started = threading.Event()
    sibling = threading.Thread(
        target=lambda: (sibling_started.set(), _call(lambda: "sibling-fetch")),
        daemon=True,
    )
    sibling.start()
    assert sibling_started.wait(timeout=5.0)
    deadline = time.monotonic() + 5.0
    while cache.stats().coalesced_hits < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert cache.stats().coalesced_hits >= 1, "sibling never attached to sync flight"
    release.set()

    owner.join(timeout=5.0)
    sibling.join(timeout=5.0)
    assert not owner.is_alive()
    assert not sibling.is_alive(), "sibling waiter hung after owner store failure"
    assert len(observed) == 2
    assert all(isinstance(o, RuntimeError) and "size boom" in str(o) for o in observed), observed
    assert cache.stats().inflight_sync == 0
    assert cache.get(key) is MISSING
    assert cache.get_or_fetch(key, lambda: "healed", ttl_s=60.0) == "healed"
    assert cache.get(key) == "healed"


def test_ephemeral_cache_sizes_non_traversed_and_re_measures_mutations():
    """Callables/code contribute bytes, and mutated cached containers are re-measured."""
    cache = EphemeralCache(max_bytes=8192, max_entry_bytes=2000, clock=_FakeClock(0.0))
    fn = lambda value: value  # noqa: E731
    code = compile("x = 1", "<cache-test>", "exec")
    assert estimate_size_bytes(fn) > 0
    assert estimate_size_bytes(code) > 0

    key = EphemeralCache.make_key("mutable-grow-beyond-entry-cap")
    payload = {"chunks": ["a" * 10] * 3}
    assert cache.set(key, payload, ttl_s=60.0) is True
    assert cache.current_bytes > 0
    payload["chunks"].extend([f"chunk-{i}-" + "b" * 100 for i in range(20)])
    assert cache.get(key) is MISSING
    assert cache.current_bytes == 0
    assert cache.stats().oversized_skips == 1

    key2 = EphemeralCache.make_key("mutable-grow-within-cap")
    payload2 = {"a": "short"}
    assert cache.set(key2, payload2, ttl_s=60.0) is True
    bytes_before = cache.current_bytes
    payload2["b"] = "y" * 20
    assert cache.get(key2) is payload2
    assert cache.current_bytes > bytes_before
    assert cache.current_bytes <= cache.max_bytes


# ── 6. Claim bar revision (unit / max_age_s) & hosted commit persistence ─────


def test_claim_records_bar_unit_and_max_age_and_revision_retires(tmp_path):
    """unit/max_age_s copied onto the claim and compared by derived invalidation."""
    from tortoise.derived_invalidation import invalidate_stale, verdicts
    from tortoise.projection.entities import _EntityHandlers

    assert {"unit", "maxAgeSeconds"} <= _EntityHandlers._POINT_DECLARED_PROPS

    def _make_world(sdk, tag: str):
        indicator = sdk._create_object(f"p95 latency [{tag}]", objectKind="workflow")
        target = sdk._create_object(
            f"Latency <= 200ms [{tag}]",
            objectKind="target",
            comparator="<=",
            threshold=200.0,
            dwell=1,
            unit="ms",
            maxAgeSeconds=3600,
        )
        goal = sdk._create_object(f"API fast [{tag}]", objectKind="goal", goalState="active")
        sdk._create_event(
            f"Reading [{tag}]",
            "measurement",
            value=150.0,
            unit="ms",
            startedAt="2026-12-17T11:50:00Z",
            aboutObject=indicator["id"],
        )
        made = judge_and_record(
            sdk,
            goal_id=goal["id"],
            indicator_id=indicator["id"],
            target=Target.from_node(target),
            now="2026-12-17T12:00:00Z",
        )
        assert made["written"] is True
        return indicator, target, goal, made

    sdk = TortoiseSDK(
        str(tmp_path / "bar-rev.db"),
        event_log_path=str(tmp_path / "bar-rev.jsonl"),
    )
    try:
        # Unit revision: the derived claim records the bar's unit, a normalized
        # re-spelling is NOT drift, and a real change retires the claim.
        _indicator, target, goal, made = _make_world(sdk, "unit")
        claim = sdk.get_entity(made["point_id"])
        assert claim["unit"] == "ms"
        assert claim["maxAgeSeconds"] == 3600.0
        assert verdicts(sdk, goal_id=goal["id"])[0].invalidation is None

        sdk.update_knowledge(target["id"], unit=" MS ")
        assert verdicts(sdk, goal_id=goal["id"])[0].invalidation is None

        sdk.update_knowledge(target["id"], unit="s")
        v = verdicts(sdk, goal_id=goal["id"])[0]
        assert v.invalidation is not None
        assert v.invalidation.reason == "target-revised"
        assert "unit" in v.invalidation.detail
        report = invalidate_stale(sdk, goal_id=goal["id"])
        assert report["counts"]["retired"] == 1
        assert sdk.get_entity(made["point_id"])["status"] == "retracted"

        # Freshness-window revision: tightening maxAgeSeconds retires the claim
        # derived under the looser window.
        _indicator2, target2, goal2, made2 = _make_world(sdk, "fresh")
        assert sdk.get_entity(made2["point_id"])["maxAgeSeconds"] == 3600.0
        sdk.update_knowledge(target2["id"], maxAgeSeconds=60)
        v2 = verdicts(sdk, goal_id=goal2["id"])[0]
        assert v2.invalidation is not None
        assert v2.invalidation.reason == "target-revised"
        assert "max_age_s" in v2.invalidation.detail
    finally:
        sdk.close()


def test_inline_source_kind_carried_through_rebuild_and_refusal_arm(tmp_path, monkeypatch):
    """Approved inline sourceKind survives rebuild; unapproved is not carried into EventRecorded."""
    sdk = TortoiseSDK(
        str(tmp_path / "source-kind.db"),
        event_log_path=str(tmp_path / "source-kind.jsonl"),
    )
    try:
        approved_url = "https://metrics.example.test/github/issue/42"
        created = sdk.create_entity(
            type="event",
            name="Issue 42 reading",
            eventKind="measurement",
            value=97.0,
            unit="ms",
            startedAt="2026-12-17T10:00:00Z",
            source={"url": approved_url, "sourceKind": "github_issue"},
        )
        eid = created["node"]["eventId"]

        def _links(event_id: str):
            rows = sdk._get_proj().g.ro_query(
                "MATCH (s:Source)-[:references]->(e:Event) "
                "WHERE e.id = $eid OR e.eventId = $eid "
                "RETURN s.url, s.sourceKind",
                params={"eid": event_id},
            ).result_set
            return [tuple(r) for r in rows]

        assert _links(eid) == [(approved_url, "github_issue")]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _links(eid) == [(approved_url, "github_issue")]

        # Unapproved sourceKind: not propagated onto EventRecorded (and the live
        # wire refuses it), so no Source link exists before OR after rebuild.
        real_refuse = sdk._refuse_unapproved_kind

        def _refuse_blocked(prop, kind):
            if kind == "blocked:kind":
                raise ValueError("unapproved pack kind")
            return real_refuse(prop, kind)

        monkeypatch.setattr(sdk, "_refuse_unapproved_kind", _refuse_blocked)
        bad_url = "https://metrics.example.test/unapproved/1"
        bad = sdk.create_entity(
            type="event",
            name="Unapproved kind reading",
            eventKind="occurrence",
            value=1.0,
            unit="ms",
            startedAt="2026-12-17T10:00:00Z",
            source={"url": bad_url, "sourceKind": "blocked:kind"},
        )
        bad_eid = bad["node"]["eventId"]
        assert _links(bad_eid) == []
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert _links(bad_eid) == []
    finally:
        sdk.close()


def test_hosted_commit_persists_reading_value_and_unit(tmp_path):
    """`_execute_commit_writes` persists typed value/unit on the Event node."""
    from tortoise.commit_schema import (
        GraphState,
        compute_client_commit_id,
        plan_commit,
        validate_payload_dict,
    )
    from tortoise.hosted_api import _execute_commit_writes

    ev_id = "ev_" + "a" * 32
    event = {
        "id": ev_id,
        "eventKind": "occurrence",
        "content": "p95 latency = 142.5 ms",
        "source_ref": "metrics.json",
        "value": 142.5,
        "unit": "ms",
        "about_entities": [],
    }
    raw = {
        "schema_version": "1",
        "session_id": "s-16631-commit",
        "client_commit_id": "",
        "captured_at": "2026-12-17T10:00:00Z",
        "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok",
                      "calibration_version": "v3"},
        "summary": "typed reading commit",
        "story_arc": "",
        "entities": [],
        "points": [],
        "events": [event],
        "operators": [],
        "telemetry": {
            "extractor": {"version": "value@1.0.0+abc+def", "mode": "byok"},
            "model": {"provider": "anthropic", "id": "m", "cfg_hash": "h"},
            "counts": {"kept": 1, "candidate": 1, "segment": 1,
                       "window": 1, "empty_windows": 0},
            "keep_ratio": 1.0, "dedup_hits": 0,
        },
    }
    raw["client_commit_id"] = compute_client_commit_id(
        raw["session_id"], raw["points"], raw["entities"], raw["operators"],
        raw["summary"], raw["story_arc"], raw["events"], [],
    )
    result, payload = validate_payload_dict(raw)
    assert result.ok, result.errors
    plan = plan_commit(payload, GraphState(), record=None)

    sdk = TortoiseSDK(
        str(tmp_path / "commit.db"),
        event_log_path=str(tmp_path / "commit.jsonl"),
    )
    try:
        _execute_commit_writes(sdk, payload, plan)
        rows = sdk._get_proj().g.ro_query(
            "MATCH (e:Event {id:$eid}) RETURN e.value, e.unit",
            params={"eid": ev_id},
        ).result_set
        assert rows and rows[0][0] == pytest.approx(142.5) and rows[0][1] == "ms"
    finally:
        sdk.close()
