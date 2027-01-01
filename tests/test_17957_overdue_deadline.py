"""#17957 — the missed daily observation deadline must not follow retry backoff.

Reproduces the issue's synthetic case: a graph observed successfully at T has
its next daily deadline at T + 24h. Fifteen unavailable attempts run ten
seconds after each due time and advance the RETRY clock by
``retry_delay_s(attempt, 86400)``. The missed-observation clock must stay at
T + 24h, so one full daily window past it (T + 48h) the graph is overdue even
while failures keep moving the retry clock.

Also pins the boundary/lease/partial-read/dedup/recovery/promotion cases and
report ↔ durable-flag parity (SQL semantics mirrored by FakeControlPlane).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.fake_control_plane import FakeControlPlane
from tortoise import consolidation_scheduler as cs
from tortoise import supabase_control as sc

T0 = datetime(2026, 12, 29, tzinfo=UTC)
WINDOW = 86400


def _seed_tenant(cp, org: str, graph: str, namespace: str):
    cp.seed("organizations", [{
        "id": org, "name": org, "graph_name": namespace, "deleted_at": None,
    }])
    cp.seed("graphs", [{
        "id": graph, "org_id": org, "name": "default", "kind": "default",
        "namespace": namespace, "status": "active", "deleted_at": None,
    }])
    return cs.EligibleGraph(org, graph, namespace)


def _row(cp, graph_id):
    return next(r for r in cp.tables["memory_consolidation_schedule"]
                if r["graph_id"] == graph_id)


def _attempt(cp, graph: cs.EligibleGraph, *, at: datetime,
             outcome: str, token: str, worker: str,
             retry_seconds: int | None = None,
             error_class: str | None = None,
             complete_at: datetime | None = None):
    claim = sc.memory_consolidation_window_claim(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, worker_id=worker,
        claim_token=token, ttl_seconds=300, window_seconds=WINDOW, now=at)
    assert claim["claimed"] is True, claim
    return sc.memory_consolidation_window_complete(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, claim_token=token,
        outcome=outcome, error_class=error_class, window_seconds=WINDOW,
        retry_seconds=retry_seconds,
        now=(complete_at if complete_at is not None else at))


def test_repeated_failures_do_not_postpone_the_daily_overdue_alert():
    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    roster = ([graph], True, None)

    # Successful observation at T establishes the next daily deadline T+24h.
    cs.run_due_sweep(
        cp=cp, roster=[graph],
        observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=T0, window_seconds=WINDOW, worker_id="success",
        mode=cs.OBSERVATION_MODE, env={})

    missed_deadline = T0 + timedelta(seconds=WINDOW)
    overdue_after = T0 + timedelta(seconds=2 * WINDOW)
    due = missed_deadline
    saw_overdue = False
    for attempt in range(1, 16):
        fail_at = due + timedelta(seconds=10)
        completed = _attempt(
            cp, graph, at=due, complete_at=fail_at,
            outcome="unavailable", token=f"tok-{attempt}",
            worker=f"w{attempt}",
            retry_seconds=cs.retry_delay_s(attempt, WINDOW),
            error_class="observation_timeout")
        assert completed["completed"] is True
        due = fail_at + timedelta(seconds=cs.retry_delay_s(attempt, WINDOW))

        report = cs.observation_window_report(
            cp, now=fail_at, window_seconds=WINDOW, roster=roster)
        entry = report["entries"][0]
        assert entry["observation_due_at"] == missed_deadline.isoformat()
        assert entry["overdue_after"] == overdue_after.isoformat()
        expected_overdue = fail_at >= overdue_after
        assert entry["overdue"] is expected_overdue, (
            f"attempt {attempt} at {fail_at.isoformat()}: expected overdue="
            f"{expected_overdue}, got {entry['overdue']} (due_at={due.isoformat()})")
        saw_overdue = saw_overdue or expected_overdue

    assert saw_overdue is True
    # At the issue's exact instant T + 5d 10h 9m 30s the report still shows one
    # failure, but the graph is now overdue.
    target = T0 + timedelta(days=5, hours=10, minutes=9, seconds=30)
    final_report = cs.observation_window_report(
        cp, now=target, window_seconds=WINDOW, roster=roster)
    assert final_report["counts"]["failed"] == 1
    assert [e["graph_id"] for e in final_report["overdue"]] == ["g_a"]
    # The alert carries the actual next retry, even though failures moved it
    # into the future beyond the missed deadline.
    expected_retry = target + timedelta(seconds=WINDOW)
    assert final_report["overdue"][0]["next_retry_at"] == (
        expected_retry.isoformat())
    final_flag = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=target)
    assert final_flag["flagged"] is True
    assert final_flag["next_retry_at"] == expected_retry.isoformat()
    assert final_flag["observation_due_at"] == missed_deadline.isoformat()
    assert final_flag["overdue_after"] == overdue_after.isoformat()


def test_never_completed_deadline_exact_boundary_lease_and_dedup():
    """Never-completed graph: first claim at T0 sets the missed deadline T0.
    One full window later (T0+W, equality included) both report and durable
    flag must agree; before it neither alerts; a live lease blocks; and one
    window's alert is emitted once."""
    base = T0 + timedelta(days=10)
    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    roster = ([graph], True, None)

    # First observation fails; retry clock moves T0 -> T0+70, deadline stays T0.
    failed = _attempt(
        cp, graph, at=base, complete_at=base + timedelta(seconds=10),
        outcome="unavailable", token="tok-1",
        worker="w1", retry_seconds=60, error_class="observation_timeout")
    assert failed["completed"] is True
    row = _row(cp, "g_a")
    assert row["observation_due_at"] == base.isoformat()
    assert datetime.fromisoformat(row["due_at"]) == base + timedelta(seconds=70)

    threshold = base + timedelta(seconds=WINDOW)
    before_report = cs.observation_window_report(
        cp, now=threshold - timedelta(seconds=1),
        window_seconds=WINDOW, roster=roster)
    before_entry = before_report["entries"][0]
    assert before_entry["overdue"] is False
    assert before_entry["overdue_after"] == threshold.isoformat()
    before_flag = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=threshold - timedelta(seconds=1))
    assert before_flag["flagged"] is False
    assert before_flag["reason"] == "not_yet_overdue"
    assert before_flag["overdue_after"] == threshold.isoformat()

    # Exact threshold: equality is overdue, report and durable flag agree; the
    # alert carries the actual next retry (now, because due_at is already past).
    at_report = cs.observation_window_report(
        cp, now=threshold, window_seconds=WINDOW, roster=roster)
    at_entry = at_report["entries"][0]
    assert at_entry["overdue"] is True
    assert at_entry["observation_due_at"] == base.isoformat()
    assert at_entry["overdue_after"] == threshold.isoformat()
    assert at_entry["next_retry_at"] == threshold.isoformat()
    flag = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=threshold)
    assert flag["flagged"] is True
    assert flag["overdue"] is True
    assert flag["observation_due_at"] == base.isoformat()
    assert flag["overdue_after"] == threshold.isoformat()
    assert flag["next_retry_at"] == threshold.isoformat()
    assert _row(cp, "g_a")["overdue_count"] == 1

    # Same-window repeat is deduped (no new operator alert / count).
    records = []

    class _Log:
        def error(self, msg, *args):
            records.append(msg % args if args else msg)

    action = cs.run_overdue_action(
        at_report, cp=cp, now=threshold + timedelta(seconds=3600), log=_Log())
    assert action["actioned"] is False
    assert records == []
    assert _row(cp, "g_a")["overdue_count"] == 1

    # Live lease across the threshold suppresses both report and durable flag;
    # after it expires exactly at the boundary both flag.
    lease_base = T0 + timedelta(days=11)
    cp2 = FakeControlPlane()
    g2 = _seed_tenant(cp2, "org-a", "g_a", "ns_a")
    first = sc.memory_consolidation_window_claim(
        cp2, org_id=g2.org_id, graph_id=g2.graph_id,
        graph_namespace=g2.graph_namespace, worker_id="w1",
        claim_token="tok-1", ttl_seconds=300, window_seconds=WINDOW,
        now=lease_base)
    assert first["claimed"] is True
    # Re-acquire shortly before the threshold with a lease crossing it.
    lease_claim = sc.memory_consolidation_window_claim(
        cp2, org_id=g2.org_id, graph_id=g2.graph_id,
        graph_namespace=g2.graph_namespace, worker_id="w2",
        claim_token="tok-2", ttl_seconds=600, window_seconds=WINDOW,
        now=lease_base + timedelta(seconds=WINDOW - 300))
    assert lease_claim["claimed"] is True
    lease_threshold = lease_base + timedelta(seconds=WINDOW)
    assert lease_claim["lease_expires_at"] == (
        lease_threshold + timedelta(seconds=300)).isoformat()
    lease_report = cs.observation_window_report(
        cp2, now=lease_threshold, window_seconds=WINDOW,
        roster=([g2], True, None))
    lease_entry = lease_report["entries"][0]
    assert lease_entry["lease_live"] is True
    assert lease_entry["overdue"] is False
    lease_flag = sc.memory_consolidation_overdue_flag(
        cp2, org_id=g2.org_id, graph_id=g2.graph_id,
        graph_namespace=g2.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=lease_threshold)
    assert lease_flag["flagged"] is False
    assert lease_flag["reason"] == "lease_held"
    after_expiry = lease_threshold + timedelta(seconds=300)
    expiry_report = cs.observation_window_report(
        cp2, now=after_expiry, window_seconds=WINDOW,
        roster=([g2], True, None))
    expiry_entry = expiry_report["entries"][0]
    assert expiry_entry["lease_live"] is False
    assert expiry_entry["overdue"] is True
    expiry_flag = sc.memory_consolidation_overdue_flag(
        cp2, org_id=g2.org_id, graph_id=g2.graph_id,
        graph_namespace=g2.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=after_expiry)
    assert expiry_flag["flagged"] is True
    assert expiry_flag["observation_due_at"] == lease_base.isoformat()
    assert expiry_flag["overdue_after"] == lease_threshold.isoformat()


def test_successful_recovery_capped_and_restart_keep_independent_deadline():
    base = T0 + timedelta(days=20)
    cp = FakeControlPlane()
    graph_a = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    graph_b = _seed_tenant(cp, "org-b", "g_b", "ns_b")
    roster = ([graph_a, graph_b], True, None)

    # A: success at base -> deadline base+W.
    observed = _attempt(
        cp, graph_a, at=base, outcome="completed_observed", token="a1",
        worker="wa1")
    assert observed["completed"] is True
    assert _row(cp, "g_a")["observation_due_at"] == (
        base + timedelta(seconds=WINDOW)).isoformat()

    # B: first attempt is CAPPED -> not a successful observation; the missed
    # deadline stays base, and repeated capped passes never move it.
    capped = _attempt(
        cp, graph_b, at=base, outcome="capped", token="b1", worker="wb1")
    assert capped["completed"] is True
    assert _row(cp, "g_b")["observation_due_at"] == base.isoformat()
    assert _row(cp, "g_b")["last_completed_at"] is None

    deadline_b = base + timedelta(seconds=WINDOW)
    overdue_after_b = deadline_b
    # Repeat capped at its next due (base+W); the missed deadline stays base.
    capped2 = _attempt(
        cp, graph_b, at=deadline_b, complete_at=deadline_b + timedelta(seconds=10),
        outcome="capped", token="b2", worker="wb2")
    assert capped2["completed"] is True
    assert _row(cp, "g_b")["observation_due_at"] == base.isoformat()
    assert _row(cp, "g_b")["attempts"] == 0  # capped resets attempts, not gap
    # One window after B's missed deadline: B is overdue even though capped
    # was recent; A (success at base, deadline base+W) is not yet overdue.
    report = cs.observation_window_report(
        cp, now=deadline_b + timedelta(seconds=11),
        window_seconds=WINDOW, roster=roster)
    by_id = {e["graph_id"]: e for e in report["entries"]}
    assert by_id["g_b"]["bucket"] == "capped"
    assert by_id["g_b"]["observation_due_at"] == base.isoformat()
    assert by_id["g_b"]["overdue_after"] == overdue_after_b.isoformat()
    assert by_id["g_b"]["overdue"] is True
    assert by_id["g_a"]["overdue"] is False
    flag_b = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph_b.org_id, graph_id=graph_b.graph_id,
        graph_namespace=graph_b.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=deadline_b + timedelta(seconds=11))
    assert flag_b["flagged"] is True
    assert flag_b["observation_due_at"] == base.isoformat()

    # A misses its next deadline via an unavailable attempt at base+W; its
    # retry clock moves but the deadline stays base+W.
    fail_a = _attempt(
        cp, graph_a, at=base + timedelta(seconds=WINDOW),
        complete_at=base + timedelta(seconds=WINDOW + 10),
        outcome="unavailable", token="a2", worker="wa2",
        retry_seconds=60, error_class="observation_timeout")
    assert fail_a["completed"] is True
    assert _row(cp, "g_a")["observation_due_at"] == (
        base + timedelta(seconds=WINDOW)).isoformat()
    assert datetime.fromisoformat(_row(cp, "g_a")["due_at"]) == (
        base + timedelta(seconds=WINDOW + 70))
    # Restart/read again at A's threshold: overdue independent of retry clock.
    a_threshold = base + timedelta(seconds=2 * WINDOW)
    restart_report = cs.observation_window_report(
        cp, now=a_threshold, window_seconds=WINDOW, roster=roster)
    a_entry = next(e for e in restart_report["entries"]
                   if e["graph_id"] == "g_a")
    assert a_entry["overdue"] is True
    assert a_entry["overdue_after"] == a_threshold.isoformat()
    assert a_entry["next_retry_at"] == a_threshold.isoformat()

    # Successful catch-up at S clears the unresolved gap: next deadline S+W,
    # so no longer overdue, and a later failure is measured from S+W.
    catch_up_at = a_threshold + timedelta(minutes=30)
    recovered = _attempt(
        cp, graph_a, at=catch_up_at, outcome="completed_observed",
        token="a3", worker="wa3")
    assert recovered["completed"] is True
    new_deadline = catch_up_at + timedelta(seconds=WINDOW)
    assert _row(cp, "g_a")["observation_due_at"] == new_deadline.isoformat()
    recovered_report = cs.observation_window_report(
        cp, now=catch_up_at + timedelta(seconds=1),
        window_seconds=WINDOW, roster=roster)
    recovered_a = next(e for e in recovered_report["entries"]
                       if e["graph_id"] == "g_a")
    assert recovered_a["bucket"] == "completed_observed"
    assert recovered_a["overdue"] is False
    assert recovered_a["overdue_after"] == (
        new_deadline + timedelta(seconds=WINDOW)).isoformat()

    # Next failure after recovery moves due_at again but keeps new_deadline.
    _attempt(
        cp, graph_a, at=new_deadline, outcome="unavailable", token="a4",
        worker="wa4", retry_seconds=60, error_class="observation_timeout")
    assert _row(cp, "g_a")["observation_due_at"] == new_deadline.isoformat()
    next_threshold = new_deadline + timedelta(seconds=WINDOW)
    next_report = cs.observation_window_report(
        cp, now=next_threshold, window_seconds=WINDOW, roster=roster)
    next_a = next(e for e in next_report["entries"] if e["graph_id"] == "g_a")
    assert next_a["overdue"] is True
    assert next_a["overdue_after"] == next_threshold.isoformat()


def test_claim_time_overdue_crossing_with_capped_and_future_retry(monkeypatch):
    """A sweep that starts before the overdue boundary and crosses it during
    enumeration records the overdue action at claim time (before catch-up work
    can overwrite evidence), including for a capped outcome whose retry clock
    advanced past the missed deadline; the alert carries the actual retry."""
    base = T0 + timedelta(days=40)
    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    _attempt(
        cp, graph, at=base, complete_at=base + timedelta(seconds=10),
        outcome="capped", token="cap-1", worker="w1")
    row = _row(cp, "g_a")
    deadline = base
    overdue_after = base + timedelta(seconds=WINDOW)
    assert row["observation_due_at"] == deadline.isoformat()
    assert datetime.fromisoformat(row["due_at"]) == (
        base + timedelta(seconds=WINDOW + 10))

    pre = overdue_after - timedelta(seconds=1)
    step = overdue_after + timedelta(seconds=20)
    clock = {"now": pre}
    monkeypatch.setattr(cs, "_ref_now", lambda n: clock["now"])

    def roster_with_slow_enumeration(control):
        clock["now"] = step
        return [graph], {}

    summary = cs.run_due_sweep(
        cp=cp, roster=roster_with_slow_enumeration,
        observe=lambda g, n, c: cs.Observation("completed_observed"),
        now=pre, window_seconds=WINDOW, worker_id="w2",
        mode=cs.OBSERVATION_MODE, env={})
    assert summary["overdue_action_pre"]["actioned"] is False
    mid = summary["overdue_action_mid"]
    assert mid is not None and mid["actioned"] is True
    assert mid["entries"][0]["graph_id"] == "g_a"
    assert mid["entries"][0]["owner"] == cs.DEFAULT_OWNER
    assert mid["entries"][0]["next_retry_at"] == step.isoformat()
    assert mid["durable"][0]["flagged"] is True
    assert mid["durable"][0]["next_retry_at"] == step.isoformat()
    row = _row(cp, "g_a")
    assert row["last_outcome"] == "completed_observed"  # catch-up success
    assert row["overdue_owner"] == cs.DEFAULT_OWNER
    assert row["overdue_count"] == 1
    assert row["overdue_flagged_at"] == step.isoformat()
    assert row["last_completed_at"] == step.isoformat()
    assert row["observation_due_at"] == (
        step + timedelta(seconds=WINDOW)).isoformat()


def test_report_and_flag_agree_and_success_observed_in_window_refusal():
    base = T0 + timedelta(days=30)
    cp = FakeControlPlane()
    graph = _seed_tenant(cp, "org-a", "g_a", "ns_a")
    roster = ([graph], True, None)
    # Successful observation at base -> deadline base+W.
    cs.run_due_sweep(
        cp=cp, roster=[graph],
        observe=lambda g, n, c: cs.Observation("completed_empty"),
        now=base, window_seconds=WINDOW, worker_id="w1",
        mode=cs.OBSERVATION_MODE, env={})
    # Within the trailing window after success: report not overdue, flag
    # refuses as observed_in_window (a successful observation is coverage).
    t = base + timedelta(hours=1)
    report = cs.observation_window_report(
        cp, now=t, window_seconds=WINDOW, roster=roster)
    entry = report["entries"][0]
    assert entry["bucket"] == "completed_empty"
    assert entry["overdue"] is False
    flag = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=t)
    assert flag["flagged"] is False
    assert flag["reason"] == "observed_in_window"

    # Failed attempt inside the trailing window at the missed deadline: both
    # report and durable flag classify overdue (no false observed_in_window).
    fail_at = base + timedelta(seconds=WINDOW + 10)
    _attempt(
        cp, graph, at=base + timedelta(seconds=WINDOW),
        complete_at=fail_at, outcome="unavailable", token="tok-1", worker="w2",
        retry_seconds=60, error_class="observation_timeout")
    threshold = base + timedelta(seconds=2 * WINDOW)
    at_threshold = threshold + timedelta(seconds=1)
    # Use a time inside the trailing window after the failed outcome.
    report2 = cs.observation_window_report(
        cp, now=threshold + timedelta(seconds=1),
        window_seconds=WINDOW, roster=roster)
    entry2 = report2["entries"][0]
    assert entry2["bucket"] == "failed"
    assert entry2["overdue"] is True
    flag2 = sc.memory_consolidation_overdue_flag(
        cp, org_id=graph.org_id, graph_id=graph.graph_id,
        graph_namespace=graph.graph_namespace, owner=cs.DEFAULT_OWNER,
        window_seconds=WINDOW, now=threshold + timedelta(seconds=1))
    assert flag2["flagged"] is True
    assert flag2["overdue"] is True
    assert flag2["observation_due_at"] == entry2["observation_due_at"]
    assert flag2["overdue_after"] == entry2["overdue_after"]
    assert flag2["next_retry_at"] == entry2["next_retry_at"]
    assert fail_at < at_threshold  # the failure is inside the trailing window
